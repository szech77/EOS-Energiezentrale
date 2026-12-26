"""SolarAssistant storage (Deye, Sunsynk, Sol-Ark) through the entities of its MQTT discovery.

SolarAssistant steers these hybrid inverters with currents in ampere and a table of six time windows
(time of use), not with a power in watt. The plugin turns each EOS command into the wanted state of
those settings and writes only what differs:

- ``limits``: charge and discharge current from watt divided by the battery voltage, whole ampere.
- ``block_discharge``: discharge current 0.
- ``grid_charge``: grid charging only in the window that is active now (and, close to a window border,
  the neighbour window), with the charge target and the grid charge current. The grid charge current
  caps the whole charge current, the PV share included.
- ``grid_discharge``: the selling work mode with the discharge current; only if it is allowed.
- ``export_allowed`` False (the feed-in price is negative, see the Einspeisesperre of the core): the select
  ``solar_export_when_battery_full`` is disabled and the work mode is a zero-export mode (the normal one if it
  is one, else the first ``Zero export to CT`` option, else ``Zero export to Load``). Afterwards the option
  ``solar_export_when_full`` decides; with ``unchanged`` the value seen right before the block comes back.
- release: the safe basic state, as ``auto``: no grid charging in any window, rest targets, both
  currents at their maximum, the normal work mode.

SolarAssistant writes one setting after the other over a serial line (about 5 s each) and reports the
new state after 3 to 55 s. Nothing here waits for it: ``_apply`` runs every control cycle, compares wanted
and reported state and writes again only after ``readback_timeout_s`` (at most ``MAX_REPEATS`` times; then
the same value only again after ``RETRY_AFTER_S``, and at once when the wanted value changes); a setting
that stays unconfirmed becomes one notice. A release is verified the same way by ``_read``, because control
no longer calls the plugin after it. In shadow mode nothing is awaited, remembered or verified: the writes
are only recorded.

The inverter keeps every written setting in flash memory, which wears out, so writes are saved:

- A current is written only when it differs from the reported one by a step (``current_step_a`` or
  ``current_step_percent`` of the wanted value, the larger one), so a voltage drifting over a rounding
  border does not rewrite it every cycle. Always exact, and at once: 0 A, the maximum (also the release),
  and at least the current that a ``required_discharge_w`` needs.
- The battery voltage of the conversion stays the last measured one while its sensor is silent (a sensor that
  reports only on change), stale or unavailable; the source is ``read_diagnostics['voltage_source']``.
"""
from datetime import datetime, timedelta, timezone
from math import ceil, floor
import re

from ..sdk import (
    BatteryDriver, BatteryFeatures, BatteryReading, DeviceReadError, HardwareAPIError, Measurement, PluginField,
    PluginInfo, PluginParameterError, UnsupportedFeature, entity_reading, number, parameters, plugin_operation,
    reading, report_plugin_read, report_time, WriteDurability,
)
from ..sdk.states import ENTITY

WINDOWS = tuple(range(1, 7))
CURRENTS = ('max_charge_current', 'max_discharge_current', 'max_grid_charge_current')
# Setting of SolarAssistant (the end of the unique id of its discovery entity) -> domain of its entity.
SETTING_DOMAINS = {
    **dict.fromkeys(CURRENTS, 'number'),
    'grid_charge': 'select', 'work_mode': 'select', 'solar_export_when_battery_full': 'select',
    **{f'voltage_point_{n}': 'number' for n in WINDOWS},
    **{f'capacity_point_{n}': 'number' for n in WINDOWS},
    **{f'grid_charge_point_{n}': 'switch' for n in WINDOWS},
}
# Defaults of the charge target and of the rest value per kind of target (voltage in V, capacity in %).
TARGETS = {'voltage': ('voltage_point', 55.2, 48.0, 10, 1000), 'capacity': ('capacity_point', 100.0, 10.0, 0, 100)}
# Reported by a select entity for on and off; the option of the entity that says it is written.
ENABLED = ('enabled', 'enable', 'on', 'yes', 'true')
DISABLED = ('disabled', 'disable', 'off', 'no', 'false')
UNAVAILABLE = (None, '', 'unknown', 'unavailable')
# A written setting that is not reported back: repeated this often after the timeout. The same value is then
# written again only after RETRY_AFTER_S (a few times a day at most, enough for an inverter that was offline
# and still too rare to wear out its memory); a changed wanted value is written at once, as always.
MAX_REPEATS = 3
RETRY_AFTER_S = 6 * 3600
# The last measured battery voltage stands in for a sensor that is stale, unavailable or unknown for this long
# (a sensor that reports only on change is silent while its value stays). A value that jumped between the
# measured and the nominal voltage would move the currents by about 10 % and be written each time. A week is
# longer than any plateau of the voltage, and a sensor that has been gone for that long no longer steers
# the currents: the nominal voltage applies again.
VOLTAGE_HOLD_S = 7 * 24 * 3600
TIME = re.compile(r'([01]?\d|2[0-3]):([0-5]\d)\Z')


def _same(first, second, band=None):
    """Whether a written value stands for the wanted one: equal, or inside ``band`` (low, high) if there is one."""
    if isinstance(first, str) or isinstance(second, str):
        return str(first).casefold() == str(second).casefold()
    if isinstance(first, bool) or isinstance(second, bool):
        return first == second
    return band[0] < first < band[1] if band is not None else abs(first - second) < .05


def _times(text):
    """Start of the six windows in minutes after midnight, from ``HH:MM,HH:MM,...``."""
    parts = [part.strip() for part in str(text).split(',')]
    found = [TIME.match(part) for part in parts]
    if len(parts) != 6 or not all(found):
        raise PluginParameterError('Six window start times (HH:MM) are required', 'window_times')
    starts = [int(row.group(1)) * 60 + int(row.group(2)) for row in found]
    if len(set(starts)) != 6:
        raise PluginParameterError('Window start times must differ', 'window_times')
    return starts


class SolarAssistant(BatteryDriver):
    info = PluginInfo('solarassistant', 'SolarAssistant (Deye, Sunsynk, Sol-Ark) through Home Assistant', 'battery')
    writes_via_home_assistant = True
    # Deye's figure for its EEPROM; other inverters can sit behind SolarAssistant, hence indirect.
    write_durability = WriteDurability(cycles=1_000_000, maker='Deye', source_url='https://akkudoktor.net/t/43283',
                                       indirect=True)
    soc_max_age = 360
    configuration = (
        PluginField('soc', 'Battery SoC (%)', domains=('sensor',)),
        PluginField('battery_power', 'Signed battery power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('battery_power_sign', 'Sign of the battery power', 'choice', default='charging_positive',
                    choices=('charging_positive', 'discharging_positive')),
        PluginField('battery_voltage', 'Battery voltage (optional)', required=False, default='', domains=('sensor',)),
        PluginField('voltage_max_age_s', 'Seconds a battery voltage counts as current', 'number', default=1800),
        PluginField('solar', 'PV power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('inverter_ac', 'Signed inverter AC power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('grid', 'Signed grid power (optional)', required=False, default='', domains=('sensor',)),
        PluginField('control_enabled', 'Allow control', 'boolean', default=False),
        PluginField('setting_entities', 'Entities of the SolarAssistant settings', 'json', default={}),
        PluginField('target_control', 'The battery is controlled by', 'choice', default='voltage',
                    choices=('voltage', 'capacity')),
        PluginField('charge_target', 'Charge target in the window', 'number', required=False, default=None),
        PluginField('idle_target', 'Rest value of the other windows', 'number', required=False, default=None),
        PluginField('window_times', 'Start of the six time windows', 'text',
                    default='01:00,05:00,09:00,13:00,17:00,21:00'),
        PluginField('window_margin_min', 'Minutes around a window border', 'number', default=5),
        PluginField('battery_nominal_voltage', 'Nominal battery voltage (V)', 'number', default=48),
        PluginField('grid_to_battery_efficiency', 'Efficiency grid to battery', 'number', default=.93),
        PluginField('max_current_a', 'Highest current (A)', 'number', required=False, default=None),
        PluginField('normal_work_mode', 'Work mode in normal operation', 'text', default='Zero export to CT'),
        PluginField('export_work_mode', 'Work mode for discharging to the grid', 'text', default='Selling first'),
        PluginField('solar_export_when_full', 'PV export when the battery is full', 'choice', default='unchanged',
                    choices=('unchanged', 'enabled', 'disabled')),
        PluginField('grid_discharge_supported', 'Allow discharging to the grid', 'boolean', default=False),
        PluginField('readback_timeout_s', 'Seconds until a setting is written again', 'number', default=120),
        PluginField('current_step_a', 'Smallest current change that is written (A)', 'number', default=2),
        PluginField('current_step_percent', 'Smallest current change that is written (% of the value)', 'number', default=5),
    )

    def __init__(self, ha, params):
        self.ha = ha
        values = parameters(self.configuration, params)
        self.values = values
        self._clock = lambda: datetime.now(timezone.utc)
        self._sent = {}
        self._releasing = False
        #: The state of the PV export select observed right before an export block began (``export_allowed``
        #: False); None outside a block and after a restart, see ``_export_select``.
        self._export_memory = None
        self.read_diagnostics = {'voltage_source': 'nominal'}
        self._held_voltage = None
        #: Settings that did not match their wanted value after the last command, and those not confirmed in time.
        self.unconfirmed = ()
        self.failing = ()
        self.enabled = values['control_enabled']
        self.sign = -1 if values['battery_power_sign'] == 'discharging_positive' else 1
        self.entities = self._entities(values['setting_entities'])
        self.ids = {key: values[key] or '' for key in ('soc', 'battery_power', 'battery_voltage', 'solar', 'inverter_ac', 'grid')}
        used = [entity for entity in (*self.ids.values(), *self.entities.values()) if entity]
        if len(used) != len(set(used)):
            raise PluginParameterError('SolarAssistant entities must be distinct', 'setting_entities')
        # A signed power is not two independent measurements of the history. Whether the storage is ready is
        # judged by its first setting (the "mode" of the storage in control).
        self.ids.update(charge_power='', discharge_power='',
                        mode=self.entities.get('max_charge_current', '') if self.enabled else '')
        self.ids.update({f'setting_{key}': entity for key, entity in self.entities.items()})
        self.measurement_keys = BatteryDriver.measurement_keys + tuple(
            key for key in ('solar', 'inverter_ac', 'grid') if self.ids[key])
        for key, low, high in (('window_margin_min', 0, 30), ('battery_nominal_voltage', 10, 1000),
                               ('grid_to_battery_efficiency', .5, 1), ('readback_timeout_s', 30, 3600),
                               ('current_step_a', 1, 50), ('current_step_percent', 0, 50),
                               ('voltage_max_age_s', 60, 21600)):
            if not low <= values[key] <= high:
                raise PluginParameterError('Invalid SolarAssistant value', key)
        if values['max_current_a'] is not None and not 1 <= values['max_current_a'] <= 1000:
            raise PluginParameterError('Invalid SolarAssistant value', 'max_current_a')
        for key in ('normal_work_mode', 'export_work_mode'):
            if any(ord(char) < 32 for char in values[key]):
                raise PluginParameterError('Invalid SolarAssistant work mode', key)
        self.starts = _times(values['window_times'])
        self.margin = timedelta(minutes=values['window_margin_min'])
        prefix, charge, idle, low, high = TARGETS[values['target_control']]
        self.target_key = prefix
        self.charge_target = charge if values['charge_target'] is None else values['charge_target']
        self.idle_target = idle if values['idle_target'] is None else values['idle_target']
        if not (low <= self.idle_target < self.charge_target <= high):
            raise PluginParameterError('Invalid SolarAssistant target', 'charge_target')
        self.window_switches = all(f'grid_charge_point_{n}' in self.entities for n in WINDOWS)
        self.has_grid_charge = self.window_switches or 'grid_charge' in self.entities
        if self.enabled:
            needed = (*CURRENTS, *(f'{self.target_key}_{n}' for n in WINDOWS))
            if any(key not in self.entities for key in needed):
                raise PluginParameterError('SolarAssistant control entities are required', 'setting_entities')
            if any(f'grid_charge_point_{n}' in self.entities for n in WINDOWS) and not self.window_switches:
                raise PluginParameterError('Either all six window switches or none', 'setting_entities')
        self.features = BatteryFeatures(
            charge_limit=self.enabled, discharge_limit=self.enabled, grid_charge=self.enabled and self.has_grid_charge,
            grid_discharge=self.enabled and values['grid_discharge_supported'] and 'work_mode' in self.entities,
            export_control=self.enabled and 'solar_export_when_battery_full' in self.entities)

    @staticmethod
    def _entities(supplied):
        found = {}
        for key, entity in supplied.items():
            domain = SETTING_DOMAINS.get(key)
            if (domain is None or not isinstance(entity, str) or not ENTITY.fullmatch(entity)
                    or not entity.startswith(domain + '.')):
                raise PluginParameterError('Invalid SolarAssistant setting entity', 'setting_entities')
            found[key] = entity
        return found

    # Reading -------------------------------------------------------------------------------------
    def _read(self, states, now):
        self._source_problems = {}
        soc = entity_reading(self, states, now, 'soc', 'soc', self.soc_max_age, ('battery_soc',), {'%'})
        # Without the signed power the plan works from the state of charge only.
        power = (entity_reading(self, states, now, 'battery_power', 'power', 120, ('battery_charge', 'battery_discharge'))
                 if self.ids['battery_power'] else None)
        sample = report_time(states, self.ids['battery_power']) if self.ids['battery_power'] else None
        extra = {key: Measurement(entity_reading(self, states, now, key, 'power', 45, (key,)), report_time(states, self.ids[key]))
                 for key in ('solar', 'inverter_ac', 'grid') if self.ids[key]}
        self._verify_release(states, now)
        return BatteryReading(soc, max(0, power * self.sign) if power is not None else None,
                              max(0, -power * self.sign) if power is not None else None,
                              report_time(states, self.ids['soc']), sample, sample, extra)

    # Wanted state --------------------------------------------------------------------------------
    def _shadow(self):
        return getattr(self.ha, 'shadow', False) is True

    def _local(self, now):
        zone = getattr(self.ha, 'time_zone', None)
        return now.astimezone(zone) if zone is not None else now.astimezone()

    def _window_at(self, local):
        """The window a clock time belongs to: the latest start up to then, else the latest of the previous day."""
        minutes = local.hour * 60 + local.minute + local.second / 60
        started = [index for index, start in enumerate(self.starts) if start <= minutes]
        return 1 + (max(started, key=lambda index: self.starts[index]) if started
                    else max(range(6), key=lambda index: self.starts[index]))

    def _row(self, states, key):
        entity = self.entities[key]
        self._operation_context = {'stage': 'control_state', 'parameter': key}
        row = states.get(entity) or self.ha.state(entity) or {}
        if row.get('state') in UNAVAILABLE:
            raise DeviceReadError('SolarAssistant setting is not available', reason='entity_unavailable')
        return row

    def _rows(self, states, keys=None):
        return {key: self._row(states, key) for key in (self.entities if keys is None else keys)}

    def _voltage(self, states, now):
        """The battery voltage for the conversion of watt to ampere.

        The measured one while it is fresh (``voltage_max_age_s``) and plausible; otherwise the last such
        measurement (``VOLTAGE_HOLD_S``), so that a sensor reporting only on change, or one that is briefly
        unavailable, does not switch the source and with it the currents. The nominal voltage applies only
        until a first measurement and after the hold."""
        entity = self.ids['battery_voltage']
        value = None
        if entity:
            value = reading(states, entity, now, 'voltage', self.values['voltage_max_age_s'])
            unit = states.get(entity, {}).get('attributes', {}).get('unit_of_measurement')
            if unit != 'V' or value is None or not 10 <= value <= 1000:
                value = None
        held = self._held_voltage
        if value is not None:
            self._held_voltage, source = (value, now), 'measured'
        elif held is not None and (now - held[1]).total_seconds() < VOLTAGE_HOLD_S:
            value, source = held[0], 'held'
        else:
            value, source = self.values['battery_nominal_voltage'], 'nominal'
        self.read_diagnostics['voltage_source'] = source
        return value

    def _maximum(self, key, row):
        self._operation_context = {'stage': 'control_bounds', 'parameter': key}
        limits = [value for value in (number(row.get('attributes', {}).get('max')), self.values['max_current_a'])
                  if value is not None]
        if not limits:
            raise ValueError('SolarAssistant current limit unknown')
        return min(limits)

    @staticmethod
    def _amps(watts, voltage, maximum):
        return min(maximum, max(0, floor(watts / voltage + 1e-9)))

    def _option(self, key, row, wanted):
        """The option of a select entity that says ``wanted`` (a text, or a flag for on and off)."""
        self._operation_context = {'stage': 'mode_option', 'parameter': key}
        options = [str(option) for option in row.get('attributes', {}).get('options', [])]
        words = (ENABLED if wanted else DISABLED) if isinstance(wanted, bool) else (str(wanted).casefold(),)
        for word in words:
            for option in options:
                if option.casefold() == word:
                    return option
        raise ValueError('Configured SolarAssistant option is not available')

    def _band(self, wanted, low, high, needed=0):
        """The reported values of a current that stand for ``wanted`` without a write: (below, above), exclusive.

        Within a step (the larger of ``current_step_a`` and ``current_step_percent`` of the wanted value) a
        reported current is left alone, but never above the highest one (an own cap of the user). Exact, so
        written at once: the lowest value (0 A), the highest (also the release) and, below the step, a
        current that is less than ``needed`` (a support discharge). The lowest value never stands for a higher
        one: 0 A blocks, so it is left only when 0 A is wanted."""
        if wanted <= low or wanted >= high:
            return wanted - .5, wanted + .5
        step = max(self.values['current_step_a'], wanted * self.values['current_step_percent'] / 100)
        return max(wanted - step, needed - .5, low + .5), min(wanted + step, high + .5)

    def _zero_export_mode(self, row):
        """The work mode while grid export is blocked: the normal one if it is a zero-export mode, else the
        first option of the select starting with ``Zero export to CT``, else ``Zero export to Load``."""
        normal = self.values['normal_work_mode']
        if normal.casefold().startswith('zero export'):
            return normal
        options = [str(option) for option in row.get('attributes', {}).get('options', [])]
        for prefix in ('zero export to ct', 'zero export to load'):
            for option in options:
                if option.casefold().startswith(prefix):
                    return option
        self._operation_context = {'stage': 'mode_option', 'parameter': 'work_mode'}
        raise ValueError('Configured SolarAssistant option is not available')

    def _export_select(self, rows, blocked):
        """The step of the PV export select (``solar_export_when_battery_full``), if there is one.

        While blocked it is disabled whatever the option says. After a block the option decides; with
        ``unchanged`` the value observed right before the block comes back (it is forgotten once the select
        reports it). After a restart in the middle of a block that value is unknown, so the select stays as it
        is: ``enabled`` ends a block reliably."""
        key = 'solar_export_when_battery_full'
        if key not in self.entities:
            return []
        flag, row = self.values['solar_export_when_full'], rows[key]
        if blocked:
            options = [str(option) for option in row.get('attributes', {}).get('options', [])]
            # Only a real option comes back later; an unavailable select leaves nothing to restore.
            if self._export_memory is None and not self._shadow() and str(row.get('state')) in options:
                self._export_memory = str(row.get('state'))
            return [(key, self._option(key, row, False))]
        memory, self._export_memory = self._export_memory, None
        if flag != 'unchanged':
            return [(key, self._option(key, row, flag == 'enabled'))]
        sent = self._sent.get(key)
        if memory is None or (str(row.get('state')).casefold() == memory.casefold()
                              and (sent is None or _same(sent['value'], memory))):
            return []
        self._export_memory = memory
        return [(key, self._option(key, row, memory))]

    def _steps(self, command, rows, states, now):
        """The wanted settings in the order they are sent, and the band of each current; ``command`` None is
        the basic state (auto)."""
        voltage = self._voltage(states, now)
        maximum = {key: self._maximum(key, rows[key]) for key in CURRENTS}
        charge_a, discharge_a = maximum['max_charge_current'], maximum['max_discharge_current']
        grid_a, charging, export, needed = 0, False, False, 0
        blocked = command is not None and command.export_allowed is False
        if command is not None:
            charge_w = 0 if command.mode == 'grid_discharge' else command.charge_w
            discharge_w = 0 if command.mode in ('block_discharge', 'grid_charge') else command.discharge_w
            # In a grid charge the grid current caps the whole charge: the PV share stays free.
            charge_a = charge_a if command.mode == 'grid_charge' else self._amps(charge_w, voltage, charge_a)
            discharge_a = self._amps(discharge_w, voltage, discharge_a)
            if command.required_discharge_w > 0:
                needed = min(maximum['max_discharge_current'], ceil(command.required_discharge_w / voltage - 1e-9))
                discharge_a = max(discharge_a, needed)
                if discharge_a * voltage + 1e-6 < command.required_discharge_w:
                    raise ValueError('SolarAssistant discharge support unavailable')
            if command.mode == 'grid_charge':
                grid_a = self._amps(command.charge_w / self.values['grid_to_battery_efficiency'], voltage,
                                    maximum['max_grid_charge_current'])
                charging = grid_a >= 1
            export = command.mode == 'grid_discharge'
        low = {key: number(rows[key].get('attributes', {}).get('min')) or 0 for key in CURRENTS}
        local = self._local(now)
        raised = {self._window_at(local + shift) for shift in (timedelta(0), -self.margin, self.margin)} if charging else set()
        targets = [(f'{self.target_key}_{n}', self.charge_target if n in raised else self.idle_target) for n in WINDOWS]
        switches = [(f'grid_charge_point_{n}', n in raised) for n in WINDOWS] if self.window_switches else []
        master = [('grid_charge', self._option('grid_charge', rows['grid_charge'], charging))] if 'grid_charge' in self.entities else []
        grid = [('max_grid_charge_current', max(low['max_grid_charge_current'], grid_a))]
        currents = [('max_charge_current', max(low['max_charge_current'], charge_a)),
                    ('max_discharge_current', max(low['max_discharge_current'], discharge_a))]
        bands = {key: self._band(wanted, low[key], maximum[key], needed if key == 'max_discharge_current' else 0)
                 for key, wanted in (*grid, *currents)}
        mode = [('work_mode', self._option('work_mode', rows['work_mode'], self.values['export_work_mode'] if export
                                           else self._zero_export_mode(rows['work_mode']) if blocked
                                           else self.values['normal_work_mode']))] if 'work_mode' in self.entities else []
        solar = self._export_select(rows, blocked)
        if charging:
            # Target and current first, then release: the inverter works through the writes in this order.
            order = targets + grid + currents + switches + master + mode + solar
        elif export:
            order = master + switches + grid + targets + currents + mode + solar
        else:
            order = master + switches + grid + targets + mode + solar + currents
        for key, wanted in order:
            if SETTING_DOMAINS[key] == 'number' and key.startswith(self.target_key):
                attrs = rows[key].get('attributes', {})
                low_, high_ = number(attrs.get('min')), number(attrs.get('max'))
                if (low_ is not None and wanted < low_) or (high_ is not None and wanted > high_):
                    self._operation_context = {'stage': 'control_bounds', 'parameter': key}
                    raise ValueError('SolarAssistant target outside entity bounds')
        return order, bands

    # Comparing and writing -----------------------------------------------------------------------
    @staticmethod
    def _matches(key, row, wanted, band=None):
        state = row.get('state')
        domain = SETTING_DOMAINS[key]
        if domain == 'switch':
            return state == ('on' if wanted else 'off')
        if domain == 'select':
            return str(state).casefold() == str(wanted).casefold()
        value = number(state)
        if value is None:
            return False
        if band is not None:
            return band[0] < value < band[1]
        return abs(value - wanted) < (.05 if key.startswith('voltage_point') else .5)

    def _write(self, key, wanted):
        self._operation_context = {'stage': 'write_command', 'parameter': key}
        if SETTING_DOMAINS[key] == 'number' and float(wanted) == int(wanted) and not key.startswith('voltage_point'):
            wanted = int(wanted)
        self.ha.set(self.entities[key], wanted)

    def _sync(self, plan, rows, now):
        """Write what differs from the reported state, once; returns (unconfirmed, failing) settings.

        A setting written less than ``readback_timeout_s`` ago is not written again; a value that differs
        from the one still on its way is written at once (the earlier one would still be applied later). A
        current close enough to the wanted one (its band) counts as the wanted one, reported or on its way.
        An unconfirmed value is written ``MAX_REPEATS`` times more, then only after ``RETRY_AFTER_S``."""
        steps, bands = plan
        shadow = self._shadow()
        timeout = self.values['readback_timeout_s']
        unconfirmed, failing = [], []
        for key, wanted in steps:
            band = bands.get(key)
            sent = None if shadow else self._sent.get(key)
            on_its_way = sent is not None and not _same(sent['value'], wanted, band)
            age = (now - sent['at']).total_seconds() if sent is not None else 0
            repeats = 0
            if self._matches(key, rows[key], wanted, band):
                if not (on_its_way and age < timeout):
                    self._sent.pop(key, None)
                    continue
            elif sent is not None and not on_its_way:
                exhausted = sent['repeats'] >= MAX_REPEATS
                if exhausted:
                    failing.append(key)
                if age < (RETRY_AFTER_S if exhausted else timeout):
                    unconfirmed.append(key)
                    continue
                repeats = min(sent['repeats'] + 1, MAX_REPEATS)
                wanted = sent['value']
            self._write(key, wanted)
            if not shadow:
                self._sent[key] = {'value': wanted, 'at': now, 'repeats': repeats}
                unconfirmed.append(key)
        if shadow:
            return [], []
        # Settings no longer wanted need no confirmation any more.
        for key in set(self._sent) - {key for key, _ in steps}:
            self._sent.pop(key)
        self.unconfirmed, self.failing = tuple(unconfirmed), tuple(failing)
        return unconfirmed, failing

    def _note(self, failing, now, error=None):
        """One notice while settings stay unconfirmed; the issue log writes it once and again when it ends."""
        scope = getattr(self, 'diagnostic_scope', 'plugin/battery') + '/readback'
        if failing or error is not None:
            error = error or HardwareAPIError('SolarAssistant settings are not confirmed', reason='settings_unconfirmed')
            report_plugin_read(self, error=error, group='readback', scope=scope, include_partial=False,
                               context={'stage': 'readback', 'parameter': failing[0] if failing else None},
                               failure_code='plugin_operation_failed', severity='warning', now=now, brief=False)
        else:
            report_plugin_read(self, group='readback', scope=scope, context={}, include_partial=False, now=now)

    def _verify_release(self, states, now):
        """Go on confirming a release: control does not call the plugin once it has released the storage."""
        if not self._releasing or self._shadow():
            return
        try:
            rows = self._rows(states)
            unconfirmed, failing = self._sync(self._steps(None, rows, states, now), rows, now)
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
        now = self._clock()
        rows = self._rows(states, ('max_charge_current', 'max_discharge_current'))
        voltage = self._voltage(states, now)
        return tuple(min(1000000, self._maximum(key, rows[key]) * voltage)
                     for key in ('max_charge_current', 'max_discharge_current'))

    @plugin_operation('apply')
    def _apply(self, command, states):
        if not self.enabled:
            raise UnsupportedFeature('SolarAssistant is read-only')
        now = self._clock()
        self._releasing = False
        rows = self._rows(states)
        _, failing = self._sync(self._steps(command, rows, states, now), rows, now)
        self._note(failing, now)

    @plugin_operation('release')
    def _release(self, states):
        if not self.enabled:
            return
        now = self._clock()
        rows = self._rows(states)
        unconfirmed, failing = self._sync(self._steps(None, rows, states, now), rows, now)
        self._note(failing, now)
        # Whether the inverter reports the basic state is checked by the next reads, not waited for here.
        self._releasing = bool(unconfirmed)


PLUGINS = (SolarAssistant,)
