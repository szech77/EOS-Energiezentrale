"""Household appliances in Home Assistant: panel requests, switching and the exchange with EOS."""
import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging
import re
from time import monotonic

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, translation

from ..energy.control.appliances import BUTTONS, RELEASES, SELECTS, SWITCHES, Appliances, domain
from ..energy.control.controller import Controller
from ..energy.sdk.failures import BackendError
from ..energy.sdk.planning import external_planning
from ..energy.sdk.power_supply import PowerSupplyReading, configured_supply, requires_pause
from ..flow.detect import PROGRAM_STARTS

_LOGGER = logging.getLogger(__name__)
# EOS gets the runs at once after a change; otherwise they are checked at this interval.
CHECK_S = 300
RETRY_S = 30
# The start of a run in progress is repeated, in case EOS lost its measurements.
START_REPEAT_S = 900
# Longest wait for Home Assistant to carry out a command; the control cycle never waits for it.
COMMAND_TIMEOUT_S = 15
# An older grid reading is no basis for an automatic start.
GRID_MAX_AGE_S = 45
OPERATIONS = ('save', 'remove', 'schedule', 'cancel', 'start', 'finish')
# Most options of a selection offered as programs.
MAX_PROGRAMS = 100
# The field a start that waits for its device names.
HOLD_FIELDS = {'program_missing': 'program', 'release_missing': 'release_entity', 'appliance_not_ready': 'state_entity',
               'power_on_unanswered': 'power_switch'}
# Waits that call for a look at the device; the others are only information.
HOLD_WARNINGS = frozenset({'program_missing', 'power_on_unanswered'})
# The language the panel got from Home Assistant; it names a translation file, so nothing else is passed on.
LANGUAGE = re.compile(r'[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?')
MAX_LABEL = 120
# Settings the Home Assistant entities of an appliance change.
ENTITY_FIELDS = frozenset({'auto', 'energy_wh', 'duration_min'})


class ApplianceService:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.appliances = None
        self.readable = True
        self.task = None
        self.confirmed = None
        self.checked_at = float('-inf')
        self.reported = {}
        self.eos_failure = None
        self.command_tasks = {}
        self.own = frozenset()

    @property
    def app(self):
        return self.coordinator.app

    def load(self):
        """Stored appliances (executor only); a damaged file is reported and left as it is."""
        if self.appliances is None and self.readable:
            appliances = Appliances(self.app.config.directory, self.app.config.zone)
            appliances.external = external_planning(self.app.config.options)
            try:
                appliances.load()
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                self.readable = False
                self.coordinator.report_failure('appliances', error, 'appliances_unreadable')
            else:
                # Starts of appliances in shadow mode are recorded next to the commands of the control areas.
                appliances.shadow = getattr(self.app, 'shadow', None)
                self.appliances = appliances
        return self.appliances

    def plan(self):
        """The last accepted EOS plan; its age is checked for every instruction."""
        plan = getattr(self.app, 'plan', None)
        return plan if isinstance(plan, dict) else None

    def status(self):
        """Fixed reason why runs cannot be planned, or None."""
        return 'unreadable' if not self.readable else self.eos_failure

    def tick(self, now):
        """One control cycle (executor, controller lock held); returns the view for the snapshot."""
        appliances = self.load()
        if appliances is None:
            return []
        plan = self.plan()
        if not self.coordinator.closing:
            appliances.reserved = self.reserved() | self.own
            appliances.paused = self.backup_operation(now)
            appliances.free_w = self.free_import(now)
            appliances.limit_w = self.app.config.options.get('grid_limit_w')
            appliances.tick(self.app.ha, plan, now)
            self.app.appliance_reserve_w = appliances.reserve_w(now)
            self.coordinator.issue_log.update('appliances_command', [
                {'id': f'appliance/{identity}', 'code': 'appliance_command', 'scope': f'appliance/{identity}',
                 'severity': 'warning', 'details': details} for identity, details in appliances.failures.items()])
            # A start that waits for the device is no failure: it is reported once and resolved when it goes on.
            self.coordinator.issue_log.update('appliances_waiting', [
                {'id': f'appliance/{identity}', 'code': 'appliance_waiting', 'scope': f'appliance/{identity}',
                 'severity': 'warning' if reason in HOLD_WARNINGS else 'info',
                 'details': {'reason': reason, 'fields': [HOLD_FIELDS[reason]]}} for identity, reason in appliances.held.items()])
            self.coordinator.issue_log.update('appliances_storage', [
                {'id': 'appliances/storage', 'code': 'appliances_unsaved', 'scope': 'appliances', 'severity': 'warning'}]
                if appliances.unsaved else [])
        return appliances.view(plan, now)

    def snapshot(self, now):
        """Appliances for a snapshot outside the regular cycle (executor, controller lock held)."""
        appliances = self.load()
        return {'appliances': [] if appliances is None else appliances.view(self.plan(), now),
                'appliances_status': self.status()}

    def backup_operation(self, now):
        """Without confirmed grid operation nothing starts on its own.

        Storage and wallbox stay paused until they are ready again (``backup_paused``); appliances only
        need the grid.
        """
        supply = getattr(self.app, 'power_supply', None)
        options = self.app.config.options
        entity = options.get('backup_mode_entity')
        states = {entity: self.app.ha.state(entity)} if entity else {}
        if entity:
            # Read again: the controller's reading may be older than a change to backup power.
            supply = configured_supply(options, states, now)
        if not isinstance(supply, PowerSupplyReading):
            return False
        return requires_pause(supply, now, options, states)

    def free_import(self, now):
        """Grid import still free for automatic starts in W; None without a grid meter.

        Missing or old readings leave nothing free, commands not measured yet count in full.
        """
        app = self.app
        if not isinstance(app, Controller) or app.source_configuration['sources'].get('grid', {}).get('source') is None:
            return None
        grid, measured = app.live.get('grid'), app.grid_sample()
        if grid is None or measured is None or not 0 <= (now - measured).total_seconds() < GRID_MAX_AGE_S:
            return 0
        pending = app.discharge_withdrawn(app.live.get('battery_discharge')) + app.storage_increase(
            app.live.get('battery_charge'), now, grid) + sum(
            vehicle.vehicle_increase(vehicle.wallbox_reading, now) for vehicle in self.coordinator.vehicle_controllers()
            if vehicle.wallbox_reading is not None)
        return app.config.options['grid_limit_w'] - grid - pending

    def stop_automatic(self):
        appliances = self.load()
        if appliances is not None:
            appliances.stop_automatic()

    # Panel requests ----------------------------------------------------------------------------
    def choices(self):
        """Entities that can be assigned; reads HA's state machine in the event loop.

        ``programs`` lists the options of every selection that may start a program. Release and state
        entities are only read, so entities controlled elsewhere stay on offer for them.
        """
        result = {'control': [], 'power': [], 'release': [], 'state': [], 'switch': [], 'programs': {}, 'chosen': {}}
        taken = self.reserved() | self.own_entities()
        for state in self.coordinator.hass.states.async_all():
            row = {'entity': state.entity_id, 'name': state.name}
            if state.domain in RELEASES:
                result['release'].append(row)
            elif state.domain == 'sensor' and state.attributes.get('device_class') == 'enum':
                result['state'].append(row)
            if state.entity_id in taken:
                continue
            kind = ('control' if state.domain in SWITCHES | BUTTONS | SELECTS else 'power' if state.domain == 'sensor'
                    and state.attributes.get('unit_of_measurement') in ('W', 'kW') else None)
            if kind:
                result[kind].append(row)
            if state.domain in SWITCHES:
                # Switches that switch the device on before its program starts; never one controlled elsewhere.
                result['switch'].append(row)
            options = state.attributes.get('options') if state.domain in SELECTS else None
            if isinstance(options, (list, tuple)):
                result['programs'][state.entity_id] = [item for item in options if isinstance(item, str)][:MAX_PROGRAMS]
                if chosen := self.chosen_program(state.entity_id):
                    result['chosen'][state.entity_id] = chosen
        return {**{kind: sorted(rows, key=lambda row: (row['name'].casefold(), row['entity']))
                   for kind, rows in result.items() if isinstance(rows, list)},
                'programs': result['programs'], 'chosen': result['chosen']}

    async def program_labels(self, programs, language):
        """The names Home Assistant shows for the options of selections, as {entity: {option: text}} (event loop).

        These are Home Assistant's own translations of the states of a selection
        (``component.<platform>.entity.select.<translation key>.state.<option>``), in the language of the
        panel's user. The option itself stays what is stored and sent; an option without a translation, a
        selection without a translation key or a translation that cannot be loaded simply has no name.
        """
        hass = self.coordinator.hass
        registry = er.async_get(hass)
        prefixes, platforms = {}, set()
        for entity_id in programs:
            entry = registry.async_get(entity_id)
            if entry is not None and entry.translation_key and entry.platform:
                prefixes[entity_id] = f'component.{entry.platform}.entity.select.{entry.translation_key}.state.'
                platforms.add(entry.platform)
        if not prefixes:
            return {}
        language = language if isinstance(language, str) and LANGUAGE.fullmatch(language) else hass.config.language
        try:
            texts = await translation.async_get_translations(hass, language, 'entity', platforms)
        except (HomeAssistantError, OSError, ValueError):
            return {}
        labels = {}
        for entity_id, prefix in prefixes.items():
            found = {option: text[:MAX_LABEL] for option in programs[entity_id]
                     if isinstance(text := texts.get(prefix + option), str) and text.strip()}
            if found:
                labels[entity_id] = found
        return labels

    def chosen_program(self, entity_id):
        """The program an appliance shows as chosen, or ''; read in the event loop.

        That is the state of the selection itself when it is one of its options. A selection that starts
        programs shows none while idle; then the only other selection of the same device whose state is one of
        these options holds it (Home Connect: "selected program").
        """
        hass = self.coordinator.hass
        state = hass.states.get(entity_id)
        options = state.attributes.get('options') if state is not None else None
        if not isinstance(options, (list, tuple)):
            return ''
        if state.state in options:
            return state.state
        registry = er.async_get(hass)
        entry = registry.async_get(entity_id)
        if entry is None or not entry.device_id:
            return ''
        found = {other.state for item in er.async_entries_for_device(registry, entry.device_id)
                 if item.domain == 'select' and item.entity_id != entity_id
                 and (other := hass.states.get(item.entity_id)) is not None and other.state in options}
        return found.pop() if len(found) == 1 else ''

    def reserved(self):
        """Every entity controlled elsewhere in the integration, e.g. the switch of any wallbox."""
        found = set()

        def collect(value):
            if isinstance(value, dict):
                for item in value.values():
                    collect(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    collect(item)
            elif isinstance(value, str):
                if value[:1] in ('[', '{'):
                    # Devices and vehicles are stored as JSON text inside the options.
                    try:
                        collect(json.loads(value))
                    except ValueError:
                        return
                elif value.split('.', 1)[0] in SWITCHES | BUTTONS:
                    found.add(value)
        collect(self.app.config.options)
        # Every vehicle has its own options; drivers add entity ids the user never had to enter.
        for config in (self.app.config, *(app.config for app in self.coordinator.vehicle_controllers())):
            collect(config.options)
            for driver in (config.battery, config.wallbox):
                ids = getattr(driver, 'ids', None)
                collect(dict(ids) if isinstance(ids, Mapping) else None)
        return frozenset(found)

    def own_entities(self):
        """Switches of this integration (event loop): one of them as appliance would control itself."""
        registry = er.async_get(self.coordinator.hass)
        if hasattr(registry, 'entities'):
            self.own = frozenset(entry.entity_id for entry in
                                 er.async_entries_for_config_entry(registry, self.coordinator.entry.entry_id))
        return self.own

    def program_advice(self, appliances):
        """Appliances started by a switch although their device has a selection that starts programs (event loop).

        Home Connect: the power switch only turns the device on, the program starts with the "active program".
        Nothing is changed; the panel only says so.
        """
        registry = er.async_get(self.coordinator.hass)
        found = {}
        for row in appliances.rows or []:
            entity = row['config']['entity']
            entry = registry.async_get(entity) if domain(entity) in SWITCHES else None
            spec = PROGRAM_STARTS.get(getattr(entry, 'platform', None))
            if spec is not None and entry.device_id and any(
                    item.domain == 'select' and item.translation_key == spec.select
                    for item in er.async_entries_for_device(registry, entry.device_id)):
                found[row['config']['id']] = 'program_start'
        return found

    async def async_request(self, values, language=None):
        """List the appliances, or apply exactly one operation first.

        ``language`` is the one of the panel's user; it only decides the names shown for programs.
        """
        coordinator = self.coordinator
        if coordinator.closing:
            raise ValueError('Integration is stopping')
        if len(values) > 1 or values.keys() - set(OPERATIONS):
            raise BackendError('Unknown appliance request', reason='unknown_fields')
        choices = self.choices()
        choices['labels'] = await self.program_labels(choices['programs'], language)
        async with coordinator.work_lock:
            def run():
                with self.app.lock:
                    appliances = self.load()
                    if appliances is None:
                        raise BackendError('Stored appliances are unreadable', reason='appliances_unreadable')
                    now = datetime.now(timezone.utc)
                    appliances.reserved = self.reserved() | self.own
                    for operation, value in values.items():
                        self.apply(appliances, operation, value, now)
                    return appliances.view(self.plan(), now)
            rows = await coordinator.hass.async_add_executor_job(run)
            if values:
                self.publish(rows)
        return {'appliances': rows, 'choices': choices}

    async def async_entity_change(self, identity, values):
        """Change single settings of one appliance from its Home Assistant entities.

        The stored appliance stays the only copy: "auto" alone keeps the run and its plan, any other
        value is an edit like one in the panel, so EOS plans the run anew.
        """
        coordinator = self.coordinator
        if coordinator.closing:
            raise ValueError('Integration is stopping')
        if not values or values.keys() - ENTITY_FIELDS:
            raise BackendError('Unknown appliance setting', reason='unknown_fields')
        self.own_entities()
        async with coordinator.work_lock:
            def run():
                with self.app.lock:
                    appliances = self.load()
                    if appliances is None:
                        raise BackendError('Stored appliances are unreadable', reason='appliances_unreadable')
                    now = datetime.now(timezone.utc)
                    appliances.reserved = self.reserved() | self.own
                    if values.keys() == {'auto'}:
                        appliances.allow_automatic(identity, values['auto'])
                    else:
                        appliances.configure({**appliances.row(identity)['config'], **values}, now)
                    return appliances.view(self.plan(), now)
            self.publish(await coordinator.hass.async_add_executor_job(run))

    def apply(self, appliances, operation, value, now):
        if operation == 'save':
            appliances.configure(value, now)
        elif not isinstance(value, str):
            raise BackendError('Invalid appliance id', reason='invalid_type')
        elif operation == 'remove':
            appliances.remove(value)
        elif operation == 'schedule':
            appliances.schedule(value, now)
        elif operation == 'cancel':
            appliances.cancel(value, now)
        elif operation == 'start':
            appliances.start(value, self.app.ha, now)
        else:
            appliances.finish(value, self.app.ha, now)

    # EOS ---------------------------------------------------------------------------------------
    def publish(self, rows):
        """Show a change at once, before the next poll, and send what follows from it."""
        if self.coordinator.data:
            self.coordinator.data = {**self.coordinator.data, 'appliances': rows}
            # Entities of the appliances, and of a new or removed one, follow at once.
            self.coordinator.async_update_listeners()
        self.schedule()

    def schedule(self):
        """Send queued commands and changed runs in the background (event loop, work lock held).

        Commands wait outside the lock: a device that hangs must not hold up storage and wallbox.
        Their results are adopted under it, and the state machine awaits every result.
        """
        appliances = self.appliances
        if appliances is None or self.coordinator.closing:
            return
        self.own_entities()
        appliances.advice = self.program_advice(appliances)
        for command in appliances.take_commands():
            # A newer command replaces one Home Assistant has not finished yet.
            previous = self.command_tasks.get(command.identity)
            if previous and not previous.done():
                previous.cancel()
            self.command_tasks[command.identity] = self.coordinator.hass.async_create_background_task(
                self._command(appliances, command), 'EOS appliance command')
        self._schedule_sync(appliances)

    async def _command(self, appliances, command):
        coordinator, error = self.coordinator, None
        kind = domain(command.entity)
        service = 'select_option' if kind in SELECTS else 'press' if kind in BUTTONS else 'turn_on' if command.on else 'turn_off'
        data = {'entity_id': command.entity, **({'option': command.option} if kind in SELECTS else {})}
        try:
            async with asyncio.timeout(COMMAND_TIMEOUT_S):
                await coordinator.hass.services.async_call(kind, service, data, blocking=True)
        except asyncio.CancelledError:
            # A newer command replaces this one; the call was made and may reach the device.
            coordinator.write_monitor.appliance_command(appliances, command)
            raise
        except Exception as caught:
            error = caught
        if error is None or isinstance(error, TimeoutError):
            coordinator.write_monitor.appliance_command(appliances, command)
        async with coordinator.work_lock:
            if coordinator.closing:
                return

            def adopt():
                with self.app.lock:
                    appliances.command_done(command, error)
                    return self.tick(datetime.now(timezone.utc))
            self.publish(await coordinator.hass.async_add_executor_job(adopt))

    def _schedule_sync(self, appliances):
        """Send changed runs and starts to EOS in the background; without appliances EOS is not asked."""
        if self.task and not self.task.done():
            return
        if appliances.external:
            return  # Another tool plans EOS: nothing is registered there, the plan is only read.
        desired, started = appliances.devices(), appliances.started()
        if not desired and not appliances.published:
            return
        clock = monotonic()
        self.reported = {name: at for name, at in self.reported.items() if name in started}
        due = {name: at for name, at in started.items() if clock - self.reported.get(name, float('-inf')) >= START_REPEAT_S}
        changed = desired != self.confirmed or bool(due)
        if clock - self.checked_at < (RETRY_S if changed and self.confirmed is None else 0 if changed else CHECK_S):
            return
        self.checked_at = clock
        self.task = self.coordinator.hass.async_create_background_task(
            self._sync(appliances, desired, due), 'EOS appliance sync')

    async def _sync(self, appliances, desired, due):
        coordinator, error = self.coordinator, None

        def remember(identities):
            with self.app.lock:
                appliances.publish(identities, datetime.now(timezone.utc))

        def send():
            eos, now = self.app.config.eos, datetime.now(timezone.utc)
            eos.set_home_appliances(owned, desired)
            for name, start in due.items():
                eos.put_measurement(name + '.run_started_at', start.timestamp(), now)
        try:
            async with coordinator.work_lock:
                if coordinator.closing:
                    return
                # Known before they are written: after a crash the next start still removes them.
                await coordinator.hass.async_add_executor_job(remember, desired)
                owned = set(appliances.published) | desired.keys()
            await coordinator.hass.async_add_executor_job(send)
        except Exception as caught:
            error = caught
        async with coordinator.work_lock:
            if coordinator.closing:
                return
            if error is not None:
                self.confirmed = None
                unsupported = isinstance(error, BackendError) and error.reason == 'appliances_unsupported'
                self.eos_failure = 'unsupported' if unsupported else 'unconfirmed'
                coordinator.report_failure('appliances_eos', error, 'appliances_unconfirmed')
                return
            if self.confirmed != desired:
                _LOGGER.info('Appliance runs sent to EOS: count=%d', len(desired))
            self.reported.update(dict.fromkeys(due, monotonic()))
            self.confirmed, self.eos_failure = desired, None
            coordinator.report_success('appliances_eos')

    def cancel(self):
        for task in (self.task, *self.command_tasks.values()):
            if task and not task.done():
                task.cancel()
