"""SolarEdge storage through Home Assistant's ``solaredge_modbus``: commands as modes and limits.

The fake shows a successful write at once, like the integration, and reads the inverter again only with
``poll``. It can lose a write or leave it without an answer. Failures come first.
"""
from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.energy.control import controller, devices
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.sdk import device_io
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.device_io import ScopedHardwareAdapter
from custom_components.eos_energiezentrale.energy.sdk.failures import (
    connection_lost, DeviceReadError, PluginParameterError,
)

from helpers.common import instruction, NOW
from helpers.controller import ControllerCase, operate

CONTROL, DEFAULT = 'select.se_storage_control_mode', 'select.se_storage_default_mode'
CHARGE, DISCHARGE = 'number.se_storage_charge_limit', 'number.se_storage_discharge_limit'
CONTROL_OPTIONS = ['disabled', 'maximize_self_consumption', 'time_of_use', 'backup_only', 'remote_control']
MODE_OPTIONS = ['solar_only', 'charge_from_clipped_solar', 'charge_from_solar', 'charge_from_solar_and_grid',
                'discharge_to_maximize_export', 'discharge_to_minimize_import', 'maximize_self_consumption']
GRID = BatteryCommand('grid_charge', 3000, 0)
LIMITS = BatteryCommand('limits', 3000, 2500)


class NoAnswer(Exception):
    """Stands for the error class of Home Assistant, which the core does not know."""


class Inverter(dict):
    """The settings of a SE10K. Outside remote control a written default mode stays hidden (measured)."""
    hidden = None

    def __setitem__(self, entity, value):
        if entity == DEFAULT and self[CONTROL] != 'remote_control':
            self.hidden = value
            return
        super().__setitem__(entity, value)
        if entity == CONTROL and value == 'remote_control' and self.hidden is not None:
            super().__setitem__(DEFAULT, self.hidden)
            self.hidden = None


class SolarEdgeEntities:
    shadow = False

    def __init__(self):
        limit = {'unit_of_measurement': 'W', 'min': 0, 'max': 1000000, 'step': 1}
        self.rows = {
            CONTROL: {'state': 'maximize_self_consumption', 'attributes': {'options': CONTROL_OPTIONS}},
            DEFAULT: {'state': 'maximize_self_consumption', 'attributes': {'options': MODE_OPTIONS}},
            CHARGE: {'state': '5000', 'attributes': dict(limit)}, DISCHARGE: {'state': '5000', 'attributes': dict(limit)}}
        for key, value, unit in (('soc', 60, '%'), ('battery', 0, 'W'), ('dc', 0, 'W'), ('ac', 0, 'W'), ('meter', 0, 'W')):
            self.rows[f'sensor.se_{key}'] = {'state': str(value), 'attributes': {'unit_of_measurement': unit}}
        self.device = Inverter({entity: self.rows[entity]['state'] for entity in (CONTROL, DEFAULT, CHARGE, DISCHARGE)})
        self.writes, self.lost, self.silent, self.no_answer = [], set(), set(), NoAnswer

    def state(self, entity):
        return deepcopy(self.rows.get(entity, {}))

    def states(self):
        return deepcopy(self.rows)

    def set(self, entity, value):
        self.writes.append((entity, value))
        if self.rows[entity]['state'] == 'unavailable':
            return  # Home Assistant skips such an entity without an error.
        if entity not in self.lost:
            self.device[entity] = str(value)
        if entity in self.silent:
            raise self.no_answer
        self.rows[entity]['state'] = str(value)

    def poll(self):
        """The integration reads the settings of the inverter (every five minutes)."""
        for entity, value in self.device.items():
            self.rows[entity]['state'] = value


def parameters(**extra):
    return {'soc': 'sensor.se_soc', 'battery_power': 'sensor.se_battery', 'control_enabled': True,
            'storage_control_mode': CONTROL, 'storage_default_mode': DEFAULT, 'charge_limit': CHARGE,
            'discharge_limit': DISCHARGE, **extra}


class Rig:
    def __init__(self, **extra):
        self.ha = SolarEdgeEntities()
        self.scope = ScopedHardwareAdapter(self.ha)
        self.parameters = parameters(**extra)
        self.driver = BATTERY_DRIVERS['solaredge_ha'](self.scope, dict(self.parameters))
        self.scope.bind(self.driver.ids.values())
        self.driver._clock = lambda: self.now
        self.at(0)
        # Long enough ago that every setting was read since. ``reload`` is a start just now.
        self.driver._started = NOW - timedelta(days=1)

    def reload(self):
        """A new plugin with the same entities: whatever the old one had pending is unknown."""
        self.driver = BATTERY_DRIVERS['solaredge_ha'](self.scope, dict(self.parameters))
        self.driver._clock = lambda: self.now
        self.driver._started = self.now

    def at(self, seconds):
        self.now = NOW + timedelta(seconds=seconds)
        for entity, row in self.ha.rows.items():
            if entity.startswith('sensor.'):
                row['last_reported'] = self.now.isoformat()

    def apply(self, command):
        """One control cycle; returns what it wrote."""
        self.driver.apply(command, self.ha.states())
        return self.wrote()

    def release(self):
        self.driver.release(self.ha.states())
        return self.wrote()

    def read(self):
        return self.driver.read(self.ha.states(), self.now)

    def wrote(self):
        writes, self.ha.writes = self.ha.writes, []
        return writes


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(device_io, 'sleep', Mock(side_effect=AssertionError('waited for a confirmation')))


def notices(rig):
    return [item for item in rig.driver.telemetry_status if item['code'] == 'plugin_operation_failed']


# Failures --------------------------------------------------------------------------------------
def test_a_write_without_an_answer_that_was_carried_out_is_not_sent_again():
    rig = Rig()
    rig.ha.silent = {CONTROL}
    assert rig.apply(LIMITS)[-1] == (CONTROL, 'remote_control')
    for seconds in (20, 200, 299):
        rig.at(seconds)
        assert rig.apply(LIMITS) == []
    rig.ha.poll()
    for seconds in (300, 360, 400):
        rig.at(seconds)
        assert rig.apply(LIMITS) == []
    assert notices(rig) == [] and rig.driver.unconfirmed == ()


def test_a_write_that_was_shown_but_lost_is_noticed_with_the_next_read_and_repeated_three_times_only():
    rig = Rig()
    rig.apply(LIMITS)
    rig.ha.lost = {DEFAULT}
    assert rig.apply(GRID) == [(DEFAULT, 'charge_from_solar_and_grid')]
    seconds = 0
    for _ in range(3):
        seconds += 300
        rig.at(seconds)
        rig.ha.poll()
        assert rig.apply(GRID) == [(DEFAULT, 'charge_from_solar_and_grid')]
    seconds += 300
    rig.at(seconds)
    rig.ha.poll()
    assert rig.apply(GRID) == [] and rig.driver.failing == ('storage_default_mode',)
    (notice,) = notices(rig)
    assert notice['details']['reason'] == 'settings_unconfirmed'
    rig.at(900 + 6 * 3600)
    assert rig.apply(GRID) == [(DEFAULT, 'charge_from_solar_and_grid')], 'once more after the long pause'


def test_grid_charging_starts_only_after_its_limit_is_shown():
    rig = Rig()
    rig.ha.silent = {CHARGE}
    assert rig.apply(GRID) == [(CHARGE, 3000)]
    rig.at(20)
    assert rig.apply(GRID) == []
    rig.at(300)
    rig.ha.poll()
    assert rig.apply(GRID) == [(DEFAULT, 'charge_from_solar_and_grid'), (CONTROL, 'remote_control')]


def test_a_grid_charge_without_an_answer_is_not_forgotten_by_a_release():
    rig = Rig()
    rig.ha.silent = {DEFAULT}
    rig.apply(GRID)
    rig.ha.silent = set()
    rig.at(20)
    rig.release()
    rig.at(40)
    rig.apply(LIMITS)
    assert rig.ha.device[DEFAULT] == 'maximize_self_consumption', 'the shown value is older than the grid charge'


def test_a_limit_without_an_answer_is_not_forgotten_while_the_battery_is_held():
    rig = Rig()
    for seconds in (0, 400):
        rig.at(seconds)
        rig.apply(BatteryCommand('limits', 1000, 2500))
    rig.ha.silent = {CHARGE}
    rig.apply(LIMITS)
    rig.ha.silent = set()
    rig.at(420)
    rig.apply(BatteryCommand('limits', 0, 0))
    rig.at(440)
    rig.apply(BatteryCommand('grid_charge', 1000, 0))
    assert rig.ha.device[DEFAULT] == 'charge_from_solar_and_grid' and rig.ha.device[CHARGE] == '1000'


def running(command, **extra):
    """A rig that has carried out ``command`` and confirmed it; ``rig.history`` keeps every later device state."""
    rig = Rig(**extra)
    for seconds in (0, 400):
        rig.at(seconds)
        rig.apply(command)
    rig.wrote()
    rig.history, write = [], rig.ha.set

    def recorded(entity, value):
        try:
            write(entity, value)
        finally:
            rig.history.append(dict(rig.ha.device))
    rig.ha.set = recorded
    return rig


def charged_above(rig, watts):
    return [row for row in rig.history if row[CONTROL] == 'remote_control'
            and row[DEFAULT] == 'charge_from_solar_and_grid' and float(row[CHARGE]) > watts]


@pytest.mark.parametrize('carried_out', [True, False])
@pytest.mark.parametrize('command', [BatteryCommand('limits', 5000, 2500), None])
def test_the_limit_of_a_grid_charge_is_not_raised_before_the_grid_charge_has_ended(command, carried_out):
    rig = running(BatteryCommand('grid_charge', 1000, 0))
    rig.ha.silent = {DEFAULT, CONTROL}
    rig.ha.lost = set() if carried_out else {DEFAULT, CONTROL}
    for seconds in (420, 440):
        rig.at(seconds)
        rig.apply(command) if command else rig.release()
    assert charged_above(rig, 1000) == []
    rig.ha.lost = rig.ha.silent = set()
    for seconds in (700, 800, 1100):
        rig.at(seconds)
        rig.ha.poll()
        rig.apply(command) if command else rig.read()
    assert rig.ha.device[CHARGE] == '5000' and charged_above(rig, 1000) == []


def test_remote_control_does_not_start_with_the_grid_charge_of_an_earlier_command():
    rig = running(GRID)
    rig.release()
    rig.at(900)
    rig.read()
    rig.ha.lost = rig.ha.silent = {DEFAULT}
    rig.apply(LIMITS)
    assert rig.ha.device[CONTROL] == 'maximize_self_consumption'
    rig.ha.lost = rig.ha.silent = set()
    rig.at(1300)
    rig.ha.poll()
    rig.apply(LIMITS)
    assert rig.ha.device[CONTROL] == 'remote_control' and rig.ha.device[DEFAULT] == 'maximize_self_consumption'


@pytest.mark.parametrize('before', [BatteryCommand('grid_discharge', 0, 4000), BatteryCommand('grid_charge', 5000, 0)])
def test_a_forced_command_is_held_while_the_limit_of_the_next_one_is_missing(before):
    rig = running(before, grid_discharge_supported=True)
    rig.ha.lost = rig.ha.silent = {CHARGE}
    command = BatteryCommand('grid_charge', 1000, 0)
    rig.at(420)
    rig.apply(command)
    assert rig.ha.device[DEFAULT] == 'solar_only'
    rig.ha.lost = rig.ha.silent = set()
    rig.ha.device[CHARGE] = '1000'
    rig.at(700)
    rig.ha.poll()
    rig.apply(command)
    assert rig.ha.device[DEFAULT] == 'charge_from_solar_and_grid'


def test_a_higher_limit_without_an_answer_does_not_interrupt_the_grid_charge():
    rig = running(BatteryCommand('grid_charge', 1000, 0))
    rig.ha.silent = {CHARGE}
    rig.at(420)
    assert rig.apply(GRID) == [(CHARGE, 3000)]


def test_a_lost_return_to_the_shown_mode_does_not_count_as_seen():
    # Neither write was answered: the grid charge was carried out, the way back was not.
    rig = running(BatteryCommand('limits', 1000, 2500))
    rig.ha.silent = {DEFAULT}
    rig.at(420)
    rig.apply(BatteryCommand('grid_charge', 1000, 0))
    rig.ha.lost = {DEFAULT}
    for seconds in (440, 460):
        rig.at(seconds)
        rig.apply(BatteryCommand('limits', 5000, 2500))
    assert charged_above(rig, 1000) == []


def test_a_write_that_home_assistant_skipped_is_no_answer():
    # The settings become unavailable in the middle of a cycle: the service call returns, nothing was sent.
    rig = running(GRID)
    rig.release()
    rig.at(900)
    rig.read()
    write = rig.ha.set

    def outage(entity, value):
        if entity == DEFAULT:
            for setting in rig.ha.device:
                rig.ha.rows[setting]['state'] = 'unavailable'
        write(entity, value)
    rig.ha.set = outage
    rig.apply(LIMITS)
    rig.ha.set = write
    rig.history.clear()
    rig.at(1300)
    rig.ha.poll()
    rig.apply(LIMITS)
    assert rig.ha.device[CONTROL] == 'remote_control' and rig.ha.device[DEFAULT] == 'maximize_self_consumption'
    assert charged_above(rig, 0) == [], 'the hidden grid charge must not start'


def test_discharging_is_blocked_although_the_end_of_the_grid_charge_has_no_answer():
    rig = running(GRID)
    rig.ha.silent = {DEFAULT}
    rig.at(420)
    rig.apply(BatteryCommand('block_discharge', 3000, 0))
    assert rig.ha.device[DEFAULT] == 'maximize_self_consumption' and rig.ha.device[DISCHARGE] == '0'


@pytest.mark.parametrize('before', [BatteryCommand('limits', 0, 0), GRID])
def test_the_battery_is_held_until_the_block_of_discharging_is_shown(before):
    rig = running(before)
    rig.ha.lost = rig.ha.silent = {DISCHARGE}
    command = BatteryCommand('block_discharge', 3000, 0)
    for seconds in (420, 440, 700):
        rig.at(seconds)
        rig.apply(command)
        assert rig.ha.device[DEFAULT] == 'solar_only' and rig.ha.device[DISCHARGE] == '5000'
    rig.ha.lost = rig.ha.silent = set()
    rig.ha.poll()
    rig.at(800)
    rig.apply(command)
    assert rig.ha.device == {CONTROL: 'remote_control', DEFAULT: 'maximize_self_consumption', CHARGE: '3000', DISCHARGE: '0'}


def test_the_block_of_discharging_also_waits_while_the_start_of_remote_control_has_no_answer():
    rig = Rig()
    rig.ha.silent = {CONTROL}
    rig.apply(BatteryCommand('limits', 0, 0))
    assert rig.ha.device[CONTROL] == 'remote_control' and rig.ha.rows[CONTROL]['state'] == 'maximize_self_consumption'
    rig.ha.lost = rig.ha.silent = {DISCHARGE}
    rig.at(20)
    rig.apply(BatteryCommand('block_discharge', 3000, 0))
    assert rig.ha.device[DEFAULT] == 'solar_only', 'the battery may be held already'


def test_a_mode_that_was_read_back_as_lost_does_not_open_a_block_of_discharging():
    rig = running(BatteryCommand('limits', 0, 0))
    rig.ha.lost = rig.ha.silent = {DEFAULT, DISCHARGE}
    rig.at(420)
    rig.apply(LIMITS)
    rig.at(800)
    rig.ha.poll()
    assert rig.ha.rows[DEFAULT]['state'] == 'solar_only'
    rig.ha.lost = rig.ha.silent = {DISCHARGE}
    rig.apply(BatteryCommand('block_discharge', 3000, 0))
    assert rig.ha.device[DEFAULT] == 'solar_only' and rig.ha.device[DISCHARGE] == '5000'


def test_an_unavailable_setting_or_a_foreign_option_writes_nothing():
    rig = Rig()
    rig.ha.rows[DISCHARGE]['state'] = 'unavailable'
    with pytest.raises(DeviceReadError):
        rig.apply(GRID)
    assert rig.wrote() == []
    # The HACS integration with the same domain names its options differently.
    rig = Rig()
    rig.ha.rows[CONTROL]['attributes']['options'] = ['Disabled', 'Remote Control']
    with pytest.raises(ValueError):
        rig.apply(LIMITS)
    assert rig.wrote() == []


def test_an_outage_of_the_inverter_neither_repeats_nor_forgets_a_command():
    # Measured on a SE10K: no connection for 74 s, all entities unavailable, the settings kept.
    rig = Rig()
    rig.apply(GRID)
    for entity in rig.ha.device:
        rig.ha.rows[entity]['state'] = 'unavailable'
    for seconds in (20, 94):
        rig.at(seconds)
        with pytest.raises(DeviceReadError):
            rig.apply(GRID)
        with pytest.raises(DeviceReadError):
            rig.release()
    assert rig.wrote() == []
    rig.ha.poll()
    for seconds in (100, 400):
        rig.at(seconds)
        assert rig.apply(GRID) == []
    assert rig.driver.unconfirmed == () and notices(rig) == []
    assert rig.release() == [(CONTROL, 'maximize_self_consumption'), (CHARGE, 5000)], 'the retry after the outage'


@pytest.fixture
def run():
    """The real control loop with this plugin and a simulated clock; ``down(second)`` changes the entities."""
    case = ControllerCase()
    case.setUp()

    def control(rig, down, seconds):
        case.config.battery = rig.driver
        case.config.options.update(wallbox_type='none', heat_entity='')
        app = controller.Controller(case.ha, case.config)
        app.remember_control, second = Mock(), [0]
        now = lambda *_: NOW + timedelta(seconds=second[0])

        def states():
            rig.at(second[0])
            rows = rig.ha.states()
            for entity in down(second[0]):
                rows[entity]['state'] = 'unavailable'
                if entity in rig.ha.device:
                    rig.ha.rows[entity]['state'] = 'unavailable'
            return {**case.states(when=now()), **rows}

        case.ha.states.side_effect = states
        case.eos.plan.side_effect = lambda *_: {'generated_at': now().isoformat(), 'instructions': [
            instruction(NOW - timedelta(minutes=5), 'SELF_CONSUMPTION')]}
        app.set_armed(True, persist=False)
        with patch.object(controller, 'datetime') as clock:
            clock.now.side_effect = now
            while second[0] <= seconds:
                operate(app, second=second[0])
                second[0] += 5
                if not down(second[0]):
                    rig.ha.poll()
        return app
    yield control
    case.doCleanups()


ENTITIES = (CONTROL, DEFAULT, CHARGE, DISCHARGE)


@pytest.mark.parametrize('entities, end', [
    ((*ENTITIES, 'sensor.se_soc', 'sensor.se_battery'), 84),  # The outage measured on a SE10K: 74 s.
    (ENTITIES, 310),  # One failed read of the settings, which the integration repeats after five minutes.
])
def test_control_resumes_by_itself_after_an_outage(run, entities, end):
    rig = Rig()
    app = run(rig, lambda second: entities if 10 <= second < end else (), 600)
    assert app.armed and not app.restore_pending and app.connection_pause is None
    app.remember_control.assert_not_called()
    assert rig.ha.device[CONTROL] == 'remote_control'


def test_a_setting_without_a_value_pauses_control_as_well(run):
    rig = Rig()
    app = run(rig, lambda second: (), 5)
    with pytest.raises(DeviceReadError) as failure:
        rig.ha.rows[DEFAULT]['state'] = 'unknown'
        rig.apply(LIMITS)
    assert app.armed and connection_lost(failure.value)


def test_an_unreachable_member_of_a_group_does_not_switch_the_others_back_and_forth():
    first, second = SolarEdgeEntities(), SolarEdgeEntities()
    pick = lambda entity: (second, entity.replace('.b_', '.')) if '.b_' in entity else (first, entity)

    class Both:
        shadow = False

        def state(self, entity):
            ha, name = pick(entity)
            return ha.state(name)

        def set(self, entity, value):
            ha, name = pick(entity)
            ha.set(name, value)

        def states(self):
            rows = {**first.states(), **{key.replace('.', '.b_', 1): row for key, row in second.states().items()}}
            return {key: {**row, 'last_reported': NOW.isoformat()} for key, row in rows.items()}

    def member(name, prefix):
        values = {key: value.replace('.', prefix, 1) if isinstance(value, str) else value
                  for key, value in parameters().items()}
        return {'id': name, 'name': name, 'kind': 'battery', 'plugin': 'solaredge_ha', 'parameters': values,
                'capacity_wh': 10000, 'charge_w': 5000, 'discharge_w': 5000}
    ha = Both()
    command = BatteryCommand('grid_charge', 4000, min_soc=10, max_soc=100)
    with patch.object(devices, 'datetime') as clock:
        clock.now.return_value = NOW
        site = devices.DeviceSite(ha, [member('a', '.'), member('b', '.b_')])
        for _, driver in site.batteries:
            driver._clock, driver._started = lambda: NOW, NOW - timedelta(days=1)
        site.apply(command, ha.states())
        assert first.device[CONTROL] == second.device[CONTROL] == 'remote_control'
        second.rows[CHARGE]['state'] = 'unavailable'
        first.writes.clear()
        counts = []
        for _ in range(6):
            with pytest.raises(DeviceReadError) as failure:
                site.apply(command, ha.states())
            assert connection_lost(failure.value)
            counts.append(len(first.writes))
    assert counts[0] <= 3 and counts == counts[:1] * 6, 'released once, then left alone'


def test_a_value_the_inverter_refused_is_not_counted_as_a_write():
    class Rejected(Exception):
        translation_key = 'rejected_value'
    rig, reported = Rig(), []
    rig.driver.write_listener = lambda *write: reported.append(write)
    rig.ha.silent, rig.ha.no_answer = {CHARGE}, Rejected
    assert (CHARGE, 3000) in rig.apply(LIMITS)
    assert reported and 'charge_limit' not in dict(reported)


def test_a_missing_setting_is_no_lost_connection_and_switches_control_off(run):
    rig = Rig()
    del rig.ha.rows[CHARGE], rig.ha.device[CHARGE]
    app = run(rig, lambda second: (), 120)
    assert not app.armed and app.connection_pause is None
    app.remember_control.assert_called_with(False)


@pytest.mark.parametrize('error', [NoAnswer, TimeoutError])
def test_a_write_without_an_answer_is_counted_once(error):
    rig, reported = Rig(), []
    rig.driver.write_listener = lambda *write: reported.append(write)
    rig.ha.silent, rig.ha.no_answer = {CHARGE}, error
    sent = rig.apply(LIMITS)
    assert (CHARGE, 3000) in sent and reported.count(('charge_limit', 3000)) == 1 and len(reported) == len(sent)


def test_a_grid_charge_without_an_answer_does_not_survive_a_reload():
    rig = Rig()
    rig.apply(LIMITS)
    rig.at(400)
    rig.ha.silent = {DEFAULT}
    rig.apply(GRID)
    rig.ha.silent = set()
    rig.release()
    assert rig.ha.rows[DEFAULT]['state'] == 'maximize_self_consumption', 'the entity still shows the old mode'
    assert rig.ha.device[DEFAULT] == 'charge_from_solar_and_grid'
    rig.reload()
    writes = rig.apply(LIMITS)
    assert rig.ha.device == {CONTROL: 'remote_control', DEFAULT: 'maximize_self_consumption', CHARGE: '3000', DISCHARGE: '2500'}
    assert writes[0] == (DEFAULT, 'maximize_self_consumption'), 'before a limit is raised and remote control starts'


def test_a_limit_without_an_answer_does_not_survive_a_reload():
    rig = Rig()
    rig.apply(GRID)
    rig.at(400)
    rig.ha.silent = {CHARGE}
    rig.apply(BatteryCommand('limits', 5000, 2500))
    assert rig.ha.device[CHARGE] == '5000' and rig.ha.rows[CHARGE]['state'] == '3000'
    rig.ha.silent = set()
    rig.reload()
    rig.apply(GRID)
    assert rig.ha.device[CHARGE] == '3000'


@pytest.mark.parametrize('command', [GRID, LIMITS, BatteryCommand('limits', 0, 0)])
def test_a_reload_writes_each_needed_setting_once_and_never_again(command):
    rig = Rig()
    rig.apply(command)
    rig.at(400)
    rig.reload()
    writes = rig.apply(command)
    assert writes and len(writes) == len({entity for entity, _ in writes})
    for seconds in (420, 700, 760, 800, 5000):
        rig.at(seconds)
        rig.ha.poll()
        assert rig.apply(command) == []
    assert rig.driver.unconfirmed == () and notices(rig) == []


def test_a_grid_charge_that_never_started_does_not_start_with_a_later_command():
    rig = Rig()
    rig.ha.lost = rig.ha.silent = {CONTROL}
    rig.apply(GRID)
    assert rig.ha.device.hidden == 'charge_from_solar_and_grid'
    rig.release()
    rig.ha.lost = rig.ha.silent = set()
    for seconds in (300, 700, 1100):
        rig.at(seconds)
        rig.ha.poll()
        rig.read()
    rig.wrote()
    assert rig.ha.rows[DEFAULT]['state'] == 'maximize_self_consumption', 'nothing shows the hidden mode'
    rig.apply(LIMITS)
    assert rig.ha.device[CONTROL] == 'remote_control' and rig.ha.device[DEFAULT] == 'maximize_self_consumption'


def test_remote_control_waits_for_the_answer_to_the_default_mode():
    rig = Rig()
    rig.ha.silent = {DEFAULT}
    rig.apply(LIMITS)
    rig.at(20)
    assert rig.apply(LIMITS) == [] and rig.ha.device[CONTROL] == 'maximize_self_consumption'
    rig.ha.silent = set()
    rig.at(90)
    writes = rig.apply(LIMITS)
    assert writes[0] == (DEFAULT, 'maximize_self_consumption') and writes[-1] == (CONTROL, 'remote_control')


def test_five_minutes_without_answers_do_not_stop_the_start_of_remote_control_for_hours():
    rig = Rig()
    rig.ha.lost = rig.ha.silent = {DEFAULT}
    for seconds in range(0, 301, 20):
        rig.at(seconds)
        rig.apply(LIMITS)
    rig.ha.lost = rig.ha.silent = set()
    for seconds in range(320, 1000, 20):
        rig.at(seconds)
        rig.apply(LIMITS)
    assert rig.ha.device[CONTROL] == 'remote_control' and rig.driver.failing == ()


def test_remote_control_that_never_got_an_answer_is_tried_again_every_hour():
    rig = Rig()
    rig.ha.silent = {DEFAULT}
    sent = []
    for seconds in range(0, 3 * 3600, 20):
        rig.at(seconds)
        if seconds % 300 == 0:
            rig.ha.poll()
        if rig.apply(LIMITS):
            sent.append(seconds)
    assert len(sent) == 6, 'four attempts, then one an hour'
    assert all(3600 <= later - before < 3640 for before, later in zip(sent[3:], sent[4:]))
    assert notices(rig) and rig.ha.device[CONTROL] == 'maximize_self_consumption'
    rig.ha.silent = set()
    rig.at(sent[-1] + 3600)
    rig.apply(LIMITS)
    assert rig.ha.device[CONTROL] == 'remote_control'


def test_a_hidden_default_mode_is_not_written_again_while_remote_control_does_not_start():
    rig = Rig()
    rig.ha.lost = rig.ha.silent = {CONTROL}
    writes = []
    for seconds in range(0, 4000, 20):
        rig.at(seconds)
        if seconds % 300 == 0:
            rig.ha.poll()
        writes += rig.apply(GRID)
    assert [entity for entity, _ in writes].count(DEFAULT) == 1
    assert [entity for entity, _ in writes].count(CONTROL) == 4


def test_a_first_command_long_after_the_start_writes_nothing_extra():
    rig = Rig()
    rig.apply(LIMITS)
    rig.at(400)
    rig.reload()
    rig.at(400 + 360)
    assert rig.apply(LIMITS) == []


def test_a_grid_charge_after_a_reload_is_held_while_its_limit_has_no_answer():
    rig = Rig()
    rig.apply(GRID)
    rig.at(400)
    rig.reload()
    rig.ha.silent = rig.ha.lost = {CHARGE}
    rig.apply(GRID)
    assert rig.ha.device[DEFAULT] == 'solar_only'


@pytest.mark.parametrize('change,field', [
    ({'storage_default_mode': ''}, 'storage_default_mode'), ({'discharge_limit': CHARGE}, 'charge_limit'),
    ({'battery_max_charge_w': 0}, 'battery_max_charge_w'), ({'readback_timeout_s': 60}, 'readback_timeout_s')])
def test_a_wrong_configuration_names_its_field(change, field):
    with pytest.raises(PluginParameterError) as error:
        Rig(**change)
    assert error.value.parameter == field


def test_read_only_and_grid_discharge_are_refused_without_permission():
    rig = Rig(control_enabled=False)
    with pytest.raises(UnsupportedFeature):
        rig.apply(LIMITS)
    assert rig.release() == []
    rig = Rig()
    with pytest.raises(UnsupportedFeature):
        rig.apply(BatteryCommand('grid_discharge', 0, 2000))
    assert rig.wrote() == []


def test_a_support_discharge_the_battery_cannot_deliver_is_refused():
    rig = Rig(battery_max_discharge_w=2000)
    with pytest.raises(ValueError):
        rig.apply(BatteryCommand('limits', 0, 3000, required_discharge_w=2500))
    assert rig.wrote() == []


def test_a_short_outage_while_a_release_is_checked_is_no_notice_a_long_one_is(caplog):
    rig = Rig()
    rig.apply(LIMITS)
    rig.release()
    for entity in rig.ha.device:
        rig.ha.rows[entity]['state'] = 'unavailable'
    rig.at(20)
    rig.read()
    assert notices(rig) == [] and 'issue active' not in caplog.text
    rig.at(60)
    rig.read()
    assert len(notices(rig)) == 1


# Commands --------------------------------------------------------------------------------------
@pytest.mark.parametrize('command,extra,mode,charge,discharge', [
    (LIMITS, {}, 'maximize_self_consumption', '3000', '2500'),
    (BatteryCommand('limits', 0, 0), {}, 'solar_only', '5000', '5000'),
    (BatteryCommand('block_discharge', 3000, 0), {}, 'maximize_self_consumption', '3000', '0'),
    (BatteryCommand('block_discharge', 3000, 0), {'block_discharge_with': 'solar_only'}, 'solar_only', '5000', '5000'),
    (GRID, {}, 'charge_from_solar_and_grid', '3000', '5000'),
    (BatteryCommand('grid_charge', 9000, 0), {}, 'charge_from_solar_and_grid', '5000', '5000'),
    (BatteryCommand('grid_discharge', 0, 2000), {'grid_discharge_supported': True},
     'discharge_to_maximize_export', '5000', '2000')])
def test_each_command_sets_its_mode_and_only_the_limits_that_matter(command, extra, mode, charge, discharge):
    rig = Rig(**extra)
    rig.apply(command)
    assert rig.ha.device == {CONTROL: 'remote_control', DEFAULT: mode, CHARGE: charge, DISCHARGE: discharge}


def test_a_small_change_of_a_limit_saves_the_write_but_zero_and_the_needed_power_do_not():
    rig = Rig()
    rig.apply(LIMITS)
    assert rig.apply(BatteryCommand('limits', 3080, 2450)) == []
    assert rig.apply(BatteryCommand('limits', 3000, 2550, required_discharge_w=2550)) == [(DISCHARGE, 2550)]
    assert rig.apply(BatteryCommand('limits', 3000, 0)) == [(DISCHARGE, 0)]


def test_the_release_frees_the_battery_and_goes_on_until_the_inverter_reports_it():
    rig = Rig()
    rig.apply(LIMITS)
    rig.ha.lost = {CONTROL}
    assert rig.release() == [(CHARGE, 5000), (DISCHARGE, 5000), (CONTROL, 'maximize_self_consumption')]
    rig.ha.lost = set()
    rig.at(300)
    rig.ha.poll()
    rig.read()
    assert rig.wrote() == [(CONTROL, 'maximize_self_consumption')]
    rig.at(700)
    rig.ha.poll()
    rig.read()
    rig.at(720)
    rig.read()
    assert rig.wrote() == [] and rig.ha.device[CONTROL] == 'maximize_self_consumption'


def test_shadow_mode_remembers_nothing_and_never_repeats_a_release():
    rig = Rig()
    rig.ha.shadow = True
    rig.ha.set = lambda entity, value: rig.ha.writes.append((entity, value))
    first = rig.apply(GRID)
    assert first and rig.apply(GRID) == first
    rig.release()
    rig.wrote()
    rig.read()
    assert rig.wrote() == [] and notices(rig) == []


# Measurements ----------------------------------------------------------------------------------
@pytest.mark.parametrize('battery,dc,solar', [(1714, 2000, 3714), (-1500, 1500, 0), (-1000, 3000, 2000), (-500, 480, 0)])
def test_pv_power_is_the_dc_power_plus_what_charges_the_battery(battery, dc, solar):
    rig = Rig(inverter_dc='sensor.se_dc', inverter_ac='sensor.se_ac', grid='sensor.se_meter')
    for key, value in (('battery', battery), ('dc', dc), ('ac', 1950), ('meter', 2397)):
        rig.ha.rows[f'sensor.se_{key}']['state'] = str(value)
    row = rig.read()
    assert (row.charge, row.discharge) == (max(0, battery), max(0, -battery))
    assert row.measurements['solar'].value == solar
    assert row.measurements['inverter_ac'].value == 1950
    assert row.measurements['grid'].value == -2397, 'SolarEdge counts exporting as positive, EOS importing'


def test_pv_power_is_unknown_without_the_battery_power():
    rig = Rig(inverter_dc='sensor.se_dc')
    rig.ha.rows['sensor.se_battery']['state'] = 'unavailable'
    row = rig.read()
    assert row.charge is None and row.measurements['solar'].value is None
