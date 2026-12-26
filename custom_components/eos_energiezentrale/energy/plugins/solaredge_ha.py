"""SolarEdge storage through the entities of Home Assistant's own ``solaredge_modbus`` integration.

The storage is steered with the control mode ``remote_control`` and the *default* mode of the inverter. The
command mode is not used: it ends after a timeout for which the integration has no entity. Commands:

- ``limits``: ``maximize_self_consumption`` with the charge and discharge limit; both 0: ``solar_only``, in
  which the battery neither charges nor discharges.
- no discharge (``block_discharge``, or ``limits`` with 0 W discharge): ``block_discharge_with`` decides.
  ``discharge_limit`` keeps storing PV surplus with a discharge limit of 0 W (measured on a SE10K).
  ``solar_only`` holds the battery, PV surplus is not stored either.
- ``grid_charge``: ``charge_from_solar_and_grid`` with the charge limit. The AC charge policy of the inverter
  must allow it; the plugin does not change that policy.
- ``grid_discharge``: ``discharge_to_maximize_export`` with the discharge limit; only if it is allowed.
- release: both limits at their maximum and the control mode ``maximize_self_consumption``.

A limit that has no effect in the wanted mode is left alone, which saves a write.

What the integration reports needs care. A successful write shows the new value at once, before the inverter
was read again; the settings are really read every five minutes. A write without an answer raises, although the
inverter usually carried it out, and the old value stays until the next read. So a setting counts as confirmed
only when it still has the wanted value ``readback_timeout_s`` after the write, and a missing answer is no failure
by itself. A value that is lost is written again at most ``MAX_REPEATS`` times, then only every ``RETRY_AFTER_S``
(a default mode outside ``remote_control`` every ``RETRY_HIDDEN_S``):
the inverter probably keeps these settings in flash memory. Nothing here waits; every control cycle compares.

After a start or a reload the plugin does not know whether a write of its predecessor is still without an answer. For
the first ``readback_timeout_s`` a shown value therefore proves nothing: each setting a command needs is written once.

Outside ``remote_control`` the inverter accepts a default mode but goes on showing the old one; the new one appears,
and acts, with the next start of remote control (measured on a SE10K). So a forced mode can lie hidden there. Before
remote control starts the default mode is always written, and only the answer to that write counts.
"""
from datetime import datetime, timezone
from math import floor

from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, DeviceReadError, HardwareAPIError, Measurement, PluginField,
    PluginInfo, PluginParameterError, UnsupportedFeature, entity_reading, number, parameters, plugin_operation,
    report_plugin_read, report_time,
)

CONTROL_MODE, DEFAULT_MODE = 'storage_control_mode', 'storage_default_mode'
CHARGE, DISCHARGE = 'charge_limit', 'discharge_limit'
SETTINGS = (CONTROL_MODE, DEFAULT_MODE, CHARGE, DISCHARGE)
LIMITS = (CHARGE, DISCHARGE)
# Options of the integration (Home Assistant 2026.12). The HACS integration of the same name has other ones.
REMOTE, SELF_CONSUMPTION = 'remote_control', 'maximize_self_consumption'
HOLD, GRID_CHARGE, EXPORT = 'solar_only', 'charge_from_solar_and_grid', 'discharge_to_maximize_export'
# Modes that draw from the grid or feed in up to their limit, whatever the house needs.
FORCED = frozenset({GRID_CHARGE, EXPORT})
# What the inverter may have, besides the shown value, before a setting was read again after a start.
UNREAD = {CONTROL_MODE: {REMOTE}, DEFAULT_MODE: FORCED, CHARGE: {1000000}, DISCHARGE: {1000000}}
UNAVAILABLE = (None, '', 'unknown', 'unavailable')
MAX_REPEATS = 3
RETRY_AFTER_S = 6 * 3600
# A hidden default mode cannot be read back, so writes that were carried out without an answer look lost as well.
RETRY_HIDDEN_S = 3600
# A read this soon after a write may still show the value before it.
SETTLE_S = 90


class SolarEdgeHA(BatteryDriver):
    info = PluginInfo('solaredge_ha', 'SolarEdge (Home Assistant solaredge_modbus)', 'battery')
    writes_via_home_assistant = True
    configuration = (
        PluginField('soc', 'Battery SoC (%)', domains=('sensor',)),
        PluginField('battery_power', 'Signed battery power', domains=('sensor',)),
        PluginField('battery_power_sign', 'Sign of the battery power', 'choice', default='charging_positive',
                    choices=('charging_positive', 'discharging_positive')),
        PluginField('inverter_dc', 'DC power of the inverter (optional)', required=False, default='', domains=('sensor',)),
        PluginField('inverter_ac', 'Signed inverter AC power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('grid', 'Signed grid power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('grid_power_sign', 'Sign of the grid power', 'choice', default='export_positive',
                    choices=('export_positive', 'import_positive')),
        PluginField('control_enabled', 'Allow control', 'boolean', default=False),
        PluginField(CONTROL_MODE, 'Storage control mode', required=False, default='', domains=('select',)),
        PluginField(DEFAULT_MODE, 'Storage default mode', required=False, default='', domains=('select',)),
        PluginField(CHARGE, 'Storage charge limit', required=False, default='', domains=('number',)),
        PluginField(DISCHARGE, 'Storage discharge limit', required=False, default='', domains=('number',)),
        PluginField('battery_max_charge_w', 'Highest charging power (W)', 'number', default=5000),
        PluginField('battery_max_discharge_w', 'Highest discharging power (W)', 'number', default=5000),
        PluginField('block_discharge_with', 'Block discharging with', 'choice', default='discharge_limit',
                    choices=('discharge_limit', 'solar_only')),
        PluginField('grid_discharge_supported', 'Allow discharging to the grid', 'boolean', default=False),
        PluginField('readback_timeout_s', 'Seconds until a setting is written again', 'number', default=360),
        PluginField('power_step_w', 'Smallest limit change that is written (W)', 'number', default=100),
    )

    def __init__(self, ha, params):
        self.ha = ha
        self.values = values = parameters(self.configuration, params)
        self._clock = lambda: datetime.now(timezone.utc)
        #: Setting -> its last write that is not confirmed yet, see ``_send``.
        self._sent = {}
        #: Settings whose shown value may be older than a write before this start, see ``_unproven``.
        self._unread, self._started = set(SETTINGS), self._clock()
        self._releasing = False
        #: Discharge power (W) the current command must reach; a reported limit below it is never close enough.
        self._needed = 0
        self.read_diagnostics = {}
        self.unconfirmed = ()
        self.failing = ()
        self.enabled = values['control_enabled']
        self.sign = -1 if values['battery_power_sign'] == 'discharging_positive' else 1
        self.grid_sign = -1 if values['grid_power_sign'] == 'export_positive' else 1
        self.ids = {key: values[key] or '' for key in ('soc', 'battery_power', 'inverter_dc', 'inverter_ac', 'grid', *SETTINGS)}
        used = [entity for entity in self.ids.values() if entity]
        for key, entity in self.ids.items():
            if entity and used.count(entity) > 1:
                raise PluginParameterError('SolarEdge entities must be distinct', key)
        # One signed power is not two independent measurements of the history.
        self.ids.update(charge_power='', discharge_power='', mode=self.ids[CONTROL_MODE] if self.enabled else '')
        self.measurement_keys = BatteryDriver.measurement_keys + tuple(
            key for key, source in (('solar', 'inverter_dc'), ('inverter_ac', 'inverter_ac'), ('grid', 'grid'))
            if self.ids[source])
        for key, low, high in (('battery_max_charge_w', 100, 1000000), ('battery_max_discharge_w', 100, 1000000),
                               ('readback_timeout_s', 330, 3600), ('power_step_w', 1, 2000)):
            if not low <= values[key] <= high:
                raise PluginParameterError('Invalid SolarEdge value', key)
        self.maximum = {CHARGE: floor(values['battery_max_charge_w']), DISCHARGE: floor(values['battery_max_discharge_w'])}
        if self.enabled:
            for key in SETTINGS:
                if not self.ids[key]:
                    raise PluginParameterError('SolarEdge control entities are required', key)
        self.features = BatteryFeatures(
            charge_limit=self.enabled, discharge_limit=self.enabled, grid_charge=self.enabled,
            grid_discharge=self.enabled and values['grid_discharge_supported'])

    # Reading -------------------------------------------------------------------------------------
    def _read(self, states, now):
        self._source_problems = {}
        soc = entity_reading(self, states, now, 'soc', 'soc', self.soc_max_age, ('battery_soc',), {'%'})
        power = entity_reading(self, states, now, 'battery_power', 'power', 120, ('battery_charge', 'battery_discharge'))
        power = power * self.sign if power is not None else None
        sample = report_time(states, self.ids['battery_power'])
        extra = {}
        if self.ids['inverter_dc']:
            extra['solar'] = self._solar(states, now, power, sample)
        for key, sign in (('inverter_ac', 1), ('grid', self.grid_sign)):
            if self.ids[key]:
                value = entity_reading(self, states, now, key, 'power', 45, (key,))
                extra[key] = Measurement(value * sign if value is not None else None, report_time(states, self.ids[key]))
        self._verify_release(states, now)
        return BatteryReading(soc, max(0, power) if power is not None else None,
                              max(0, -power) if power is not None else None,
                              report_time(states, self.ids['soc']), sample, sample, extra)

    def _solar(self, states, now, power, sample):
        """PV power: what the inverter takes from its DC side plus what charges the battery there."""
        inverter = entity_reading(self, states, now, 'inverter_dc', 'power', 45, ('solar',))
        stamp = report_time(states, self.ids['inverter_dc'])
        stamps = [value for value in (stamp, sample) if value is not None]
        if inverter is None or power is None:
            return Measurement(None, stamp)
        return Measurement(max(0, inverter + power), min(stamps) if stamps else None)

    # Wanted state --------------------------------------------------------------------------------
    def _shadow(self):
        return getattr(self.ha, 'shadow', False) is True

    def _rows(self, states):
        rows = {}
        for key in SETTINGS:
            self._operation_context = {'stage': 'control_state', 'parameter': key}
            row = states.get(self.ids[key]) or self.ha.state(self.ids[key]) or {}
            if row.get('state') in UNAVAILABLE:
                error = DeviceReadError('SolarEdge setting is not available', reason='entity_unavailable')
                if row.get('state') in ('unavailable', 'unknown'):
                    # The integration did not get the setting from the inverter: control pauses and resumes. A
                    # missing entity is a fault of the configuration and switches control off.
                    raise error from ConnectionError()
                raise error
            rows[key] = row
        return rows

    def _steps(self, command):
        """The wanted settings in the order they are sent; ``command`` None is the release."""
        self._needed = command.required_discharge_w if command is not None else 0
        if command is None:
            return [(CHARGE, self.maximum[CHARGE]), (DISCHARGE, self.maximum[DISCHARGE]), (CONTROL_MODE, SELF_CONSUMPTION)]
        charge = floor(min(command.charge_w, self.maximum[CHARGE]))
        discharge = floor(min(command.discharge_w, self.maximum[DISCHARGE]))
        if command.mode in ('block_discharge', 'grid_charge'):
            discharge = 0
        if discharge + 1 <= command.required_discharge_w:
            raise ValueError('SolarEdge discharge support unavailable')
        if command.mode == 'grid_charge' and charge > 0:
            mode, limits = GRID_CHARGE, [(CHARGE, charge)]
        elif command.mode == 'grid_discharge' and discharge > 0:
            mode, limits = EXPORT, [(DISCHARGE, discharge)]
        elif discharge > 0:
            mode, limits = SELF_CONSUMPTION, [(CHARGE, charge), (DISCHARGE, discharge)]
        elif charge > 0 and self.values['block_discharge_with'] == 'discharge_limit':
            mode, limits = SELF_CONSUMPTION, [(CHARGE, charge), (DISCHARGE, 0)]
        else:
            mode, limits = HOLD, []
        return [*limits, (DEFAULT_MODE, mode), (CONTROL_MODE, REMOTE)]

    def _check(self, steps, rows):
        """Refuse a command the entities cannot carry out before anything is written."""
        for key, wanted in steps:
            attributes = rows[key].get('attributes', {})
            if key in LIMITS:
                self._operation_context = {'stage': 'control_units', 'parameter': key}
                if attributes.get('unit_of_measurement') != 'W':
                    raise ValueError('SolarEdge limit must use W')
                self._operation_context = {'stage': 'control_bounds', 'parameter': key}
                low, high = number(attributes.get('min')), number(attributes.get('max'))
                if low is None or high is None or not low <= wanted <= high:
                    raise ValueError('SolarEdge limit outside entity bounds')
            elif wanted not in attributes.get('options', []):
                self._operation_context = {'stage': 'mode_option', 'parameter': key}
                raise ValueError('SolarEdge option is not available')

    # Comparing and writing -----------------------------------------------------------------------
    def _same(self, key, value, wanted):
        """Whether a value stands for the wanted one. A limit may differ by less than a step, but 0 W and the
        maximum are exact: 0 W blocks, and the release must really free the battery."""
        if key not in LIMITS:
            return value == wanted
        value = number(value)
        if value is None:
            return False
        exact = wanted <= 0 or wanted >= self.maximum[key]
        if exact:
            return abs(value - wanted) < .5
        if key == DISCHARGE and value + 1 <= self._needed:
            return False
        return 0 < value <= self.maximum[key] and abs(value - wanted) < self.values['power_step_w']

    def _unproven(self, key):
        """Whether a write from before this start may still hide behind the shown value."""
        return key in self._unread and not self._shadow()

    def _dormant(self, key, rows):
        """Whether the shown default mode says nothing: outside remote control a written one stays hidden."""
        return key == DEFAULT_MODE and rows[CONTROL_MODE].get('state') != REMOTE and not self._shadow()

    def _possible(self, key, rows):
        """The values the inverter may have now: the shown one, one that was sent, and those before it that a write
        without an answer may not have replaced."""
        sent = None if self._shadow() else self._sent.get(key)
        if self._dormant(key, rows):
            return {sent['value']} if sent is not None and sent['answered'] else {
                rows[key].get('state'), *FORCED, *((sent['value'],) if sent is not None else ())}
        pending = sent is not None and not sent.get('read')  # Read since: the shown value is the real one.
        return ({rows[key].get('state')} | ({sent['value'], *sent['older']} if pending else set())
                | (UNREAD[key] if self._unproven(key) else set()))

    def _send(self, key, wanted, rows, now, repeats):
        """Write one setting; False when no answer came (it may have been carried out all the same)."""
        self._operation_context = {'stage': 'write_command', 'parameter': key}
        answered, possible = True, self._possible(key, rows)
        try:
            self.ha.set(self.ids[key], wanted)
        except (PermissionError, ValueError):
            raise  # Never sent: a fault of the configuration, not of the inverter.
        except Exception as error:
            # Home Assistant's own error class is unknown to this layer. The read-back decides.
            answered = False
            if not (self._shadow() or isinstance(error, TimeoutError)
                    or getattr(error, 'translation_key', None) == 'rejected_value'):
                # Probably carried out, so it counts as a write. The adapter reports only a timeout itself, and a
                # value the inverter refused is no write.
                self.written(key, wanted)
        else:
            if not self._shadow():
                # Home Assistant skips an entity that became unavailable meanwhile without an error: nothing was sent.
                try:
                    answered = self.ha.state(self.ids[key]).get('state') not in UNAVAILABLE
                except Exception:
                    answered = False  # The read-back decides.
        if not self._shadow():
            self._unread.discard(key)
            # ``blind``: the wanted value was shown before the write already, so seeing it proves nothing yet.
            self._sent[key] = {'value': wanted, 'at': now, 'repeats': repeats, 'shown': answered, 'answered': answered,
                               'older': () if answered else tuple(possible - {wanted}),
                               'blind': not answered and self._same(key, rows[key].get('state'), wanted)}
            if key == CONTROL_MODE and wanted == REMOTE and DEFAULT_MODE in self._sent:
                # Only now the default mode can be read back.
                self._sent[DEFAULT_MODE].update(at=now, shown=False)
        return answered

    def _step(self, key, wanted, rows, now, unconfirmed, failing):
        """Compare one setting and write it if needed; whether the inverter can be taken to have it."""
        shadow, timeout = self._shadow(), self.values['readback_timeout_s']
        dormant = self._dormant(key, rows)
        matches = not dormant and self._same(key, rows[key].get('state'), wanted)
        sent = None if shadow else self._sent.get(key)
        if dormant and sent is not None and sent['answered'] and sent['value'] == wanted:
            return True  # It waits in the inverter for remote control; writing it again would change nothing.
        age = (now - sent['at']).total_seconds() if sent is not None else 0
        if matches and (sent is None or age >= timeout) and not self._unproven(key):
            if not shadow:
                self._sent.pop(key, None)
            return True
        repeats = 0
        # Another value on its way: the shown one may be older, so the wanted one is written in any case.
        if sent is not None and self._same(key, sent['value'], wanted):
            if matches:
                unconfirmed.append(key)
                if sent['blind']:
                    return False
                sent.update(shown=True, older=())
                return True
            sent['blind'] = False
            exhausted = sent['repeats'] >= MAX_REPEATS
            # A hidden default mode cannot be read back: once more soon, then at the pace of the others, so that a
            # few minutes without answers do not use up the repeats.
            lost = age >= (SETTLE_S if sent['shown'] or dormant and not sent['repeats'] else timeout)
            if lost and exhausted:
                failing.append(key)
            if not lost or exhausted and age < (RETRY_HIDDEN_S if dormant else RETRY_AFTER_S):
                unconfirmed.append(key)
                return sent['shown'] and not lost
            repeats = min(sent['repeats'] + 1, MAX_REPEATS)
        answered = self._send(key, wanted, rows, now, repeats)
        if not shadow:
            unconfirmed.append(key)
        return answered

    def _sync(self, steps, rows, now):
        """Write what differs; returns the (unconfirmed, failing) settings.

        A forced charge or discharge never runs with a higher limit than allowed. It starts only once its limit is
        shown; until then one that is running already is held. It is left before a limit is raised for the next
        command, and remote control starts only once an old forced mode is replaced. A battery that is held or charged
        from the grid is held until a discharge limit of 0 W is shown."""
        if (now - self._started).total_seconds() >= self.values['readback_timeout_s']:
            self._unread.clear()
        for sent in self._sent.values():
            sent['read'] = (now - sent['at']).total_seconds() >= self.values['readback_timeout_s']
        wanted, (first, *_) = dict(steps), [key for key, _ in steps if key not in LIMITS]
        modes = self._possible(DEFAULT_MODE, rows) & FORCED
        forced, leaving = wanted.get(DEFAULT_MODE) in FORCED, modes - {wanted.get(DEFAULT_MODE)}
        running = modes and REMOTE in self._possible(CONTROL_MODE, rows)
        if leaving and not forced:
            # Blocking the discharge is safe in every mode and must not wait for the answer to the new one.
            steps = sorted(steps, key=lambda step: (step != (DISCHARGE, 0), step[0] != first))
        # The battery is not discharging for the house now: a block must not open that because its 0 W got lost.
        closed = (REMOTE in self._possible(CONTROL_MODE, rows)
                  and self._possible(DEFAULT_MODE, rows) <= {HOLD, *FORCED})
        unconfirmed, failing = [], []
        for key, value in steps:
            before = self._possible(key, rows)
            if self._step(key, value, rows, now, unconfirmed, failing):
                continue
            if key in LIMITS:
                if not forced and not (closed and (key, value) == (DISCHARGE, 0)):
                    continue
                if running and (leaving or any((number(other) or 0) > value for other in before)):
                    self._step(DEFAULT_MODE, HOLD, rows, now, unconfirmed, failing)
                break
            if leaving:
                break
        if self._shadow():
            return (), ()
        for key in set(self._sent) - set(wanted):
            # The command does not need this setting, but the shown value may still be older than its last write: a
            # later command must not take it for the real one. After the timeout it was read again.
            if (now - self._sent[key]['at']).total_seconds() >= self.values['readback_timeout_s']:
                self._sent.pop(key)
        self.unconfirmed, self.failing = tuple(unconfirmed), tuple(failing)
        return self.unconfirmed, self.failing

    def _note(self, failing, now, error=None):
        """One notice while settings stay unconfirmed; it ends when they are confirmed."""
        scope = getattr(self, 'diagnostic_scope', 'plugin/battery') + '/readback'
        if failing or error is not None:
            error = error or HardwareAPIError('SolarEdge settings are not confirmed', reason='settings_unconfirmed')
            report_plugin_read(self, error=error, group='readback', scope=scope, include_partial=False,
                               context={'stage': 'readback', 'parameter': failing[0] if failing else None},
                               failure_code='plugin_operation_failed', severity='warning', now=now,
                               brief=isinstance(error, DeviceReadError))
        else:
            report_plugin_read(self, group='readback', scope=scope, context={}, include_partial=False, now=now)

    def _command(self, command, states, now):
        rows, steps = self._rows(states), self._steps(command)
        self._check(steps, rows)
        return self._sync(steps, rows, now)

    def _verify_release(self, states, now):
        """Go on confirming a release: control does not call the plugin once it has released the storage."""
        if not self._releasing or self._shadow():
            return
        try:
            unconfirmed, failing = self._command(None, states, now)
        except (OSError, ValueError, RuntimeError) as error:
            self._note((), now, error)
            return
        self._note(failing, now)
        self._releasing = bool(unconfirmed)

    # Commands ------------------------------------------------------------------------------------
    @plugin_operation('power_limits')
    def power_limits(self, states):
        if not self.enabled:
            return None
        # A storage group asks every member before it writes to the first one. Without this check an unreachable
        # inverter would fail only after that, and the other members were switched back and forth in every cycle.
        self._rows(states)
        return self.maximum[CHARGE], self.maximum[DISCHARGE]

    @plugin_operation('apply')
    def _apply(self, command, states):
        if not self.enabled:
            raise UnsupportedFeature('SolarEdge is read-only')
        self._releasing = False
        now = self._clock()
        _, failing = self._command(command, states, now)
        self._note(failing, now)

    @plugin_operation('release')
    def _release(self, states):
        if not self.enabled:
            return
        now = self._clock()
        unconfirmed, failing = self._command(None, states, now)
        self._note(failing, now)
        # Whether the inverter keeps the released state is checked by the next reads, not waited for here.
        self._releasing = bool(unconfirmed)


PLUGINS = (SolarEdgeHA,)
