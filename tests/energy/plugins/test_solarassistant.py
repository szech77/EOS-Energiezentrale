"""SolarAssistant storage (Deye, Sunsynk, Sol-Ark): commands as settings, read back without waiting.

The inverter reports a written setting only after 3 to 55 s. The fake inverter either obeys at once or
holds the writes back (``instant`` False) until the test delivers them. Failures come first.
"""
from datetime import timedelta
import logging
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.control.shadow import AreaAdapter, ShadowState
from custom_components.eos_energiezentrale.energy.control.write_monitor import WriteMonitor
from custom_components.eos_energiezentrale.energy.sdk import device_io
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.device_io import ScopedHardwareAdapter
from custom_components.eos_energiezentrale.energy.sdk.failures import DeviceReadError, PluginParameterError
from helpers.common import NOW
from helpers.solarassistant import (CHARGE_V, IDLE_V, Rig, SolarAssistantHA, entity, normal_day, parameters,
                                    reporting_on_change_day)

GRID = BatteryCommand('grid_charge', 5000, 0)
AUTO_STATE = {'grid_charge': 'Disabled', 'max_grid_charge_current': '0', 'voltage_point_3': str(IDLE_V),
              'grid_charge_point_3': 'off'}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Nothing of the plugin may wait for the inverter."""
    monkeypatch.setattr(device_io, 'sleep', Mock(side_effect=AssertionError('waited for a confirmation')))


def notices(rig):
    return [item for item in rig.driver.telemetry_status if item['code'] == 'plugin_operation_failed']


# Failures --------------------------------------------------------------------------------------
def test_a_setting_never_reported_is_written_again_after_the_timeout_three_times_then_only_after_six_hours():
    # One window for the whole afternoon and night, so that the wanted state does not change with the clock.
    rig = Rig(instant=False, window_times='04:00,05:00,06:00,07:00,08:00,09:00')
    rig.apply(GRID)
    first = rig.wrote()
    assert first['grid_charge'] == 'Enabled' and first['grid_charge_point_6'] is True
    for seconds in (5, 60, 119):
        rig.at(seconds=seconds)
        rig.apply(GRID)
        assert rig.wrote() == {}, 'inside the timeout nothing is sent again'
    assert notices(rig) == []
    for seconds in (120, 240, 360):
        rig.at(seconds=seconds)
        rig.apply(GRID)
        assert rig.wrote() == first
        rig.at(seconds=seconds + 60)
        rig.apply(GRID)
        assert rig.wrote() == {}
    rig.at(seconds=959)
    rig.apply(GRID)
    assert rig.wrote() == {} and set(rig.driver.failing) == set(first)
    # One notice, with a fixed cause and without any entity or value.
    (notice,) = notices(rig)
    assert notice['details']['reason'] == 'settings_unconfirmed' and notice['details']['stage'] == 'readback'
    assert 'test_inverter' not in str(notice)
    # The value is not written endlessly: not after ten minutes, not after hours, until six hours have passed.
    # The pause counts from the last write, at 360 s.
    for seconds in (960, 1560, 3 * 3600, 360 + 6 * 3600 - 1):
        rig.at(seconds=seconds)
        rig.apply(GRID)
        assert rig.wrote() == {}
    rig.at(seconds=360 + 6 * 3600)
    rig.apply(GRID)
    assert rig.wrote() == first, 'once after the long pause'
    rig.at(seconds=360 + 6 * 3600 + 120)
    rig.apply(GRID)
    assert rig.wrote() == {} and len(notices(rig)) == 1, 'no new round of repeats, and still one notice'
    rig.at(seconds=360 + 12 * 3600)
    rig.apply(GRID)
    assert rig.wrote() == first


def test_a_late_report_ends_the_wait_without_another_write_and_clears_the_notice():
    rig = Rig(instant=False)
    rig.apply(GRID)
    rig.writes()
    rig.at(seconds=40)
    rig.ha.deliver()
    rig.apply(GRID)
    assert rig.writes() == [] and rig.driver.unconfirmed == () and notices(rig) == []
    # A late report after the repeats ended the notice, too.
    rig = Rig(instant=False)
    rig.apply(GRID)
    for seconds in (120, 240, 360, 420):
        rig.at(seconds=seconds)
        rig.apply(GRID)
    assert notices(rig)
    rig.ha.deliver()
    rig.apply(GRID)
    assert notices(rig) == [] and rig.driver.failing == ()


def test_a_changed_command_overwrites_the_one_still_on_its_way():
    rig = Rig(instant=False)
    rig.apply(GRID)
    rig.writes()
    rig.at(seconds=5)
    # Nothing is reported yet: grid charging still reads "Disabled", which is what the new command wants.
    rig.apply(BatteryCommand('limits', 0, 0))
    wrote = rig.wrote()
    assert wrote['grid_charge'] == 'Disabled' and wrote['grid_charge_point_3'] is False
    assert wrote['voltage_point_3'] == IDLE_V
    rig.ha.deliver()
    assert (rig.state('grid_charge'), rig.state('grid_charge_point_3'), rig.state('voltage_point_3')) == ('Disabled', 'off', str(IDLE_V))


def test_an_unavailable_or_missing_setting_sends_nothing_and_says_which_cause():
    for broken in ({'state': 'unavailable'}, {'state': 'unknown'}, {}):
        rig = Rig()
        rig.ha.rows[entity('max_grid_charge_current')] = broken
        with pytest.raises(DeviceReadError) as error:
            rig.apply(GRID)
        assert error.value.reason == 'entity_unavailable'
        # Control retries a brief read failure, so the notice waits for the grace; the cause names the setting.
        assert error.value._plugin_failure_context['parameter'] == 'max_grid_charge_current'
        assert rig.writes() == []
        with pytest.raises(DeviceReadError):
            rig.release()
        assert rig.writes() == []


def test_an_unknown_work_mode_or_option_is_refused_before_anything_is_written():
    rig = Rig(normal_work_mode='Eco')
    with pytest.raises(ValueError):
        rig.apply(GRID)
    assert rig.writes() == []
    # The select entity of grid charging offers neither "enabled" nor "on".
    rig = Rig()
    rig.ha.rows[entity('grid_charge')]['attributes']['options'] = ['Normal', 'Smart']
    with pytest.raises(ValueError):
        rig.apply(GRID)
    assert rig.writes() == []


def test_a_target_outside_the_bounds_of_its_entity_is_refused():
    rig = Rig(charge_target=62)
    with pytest.raises(ValueError):
        rig.apply(GRID)
    assert rig.writes() == []


def test_a_release_is_confirmed_by_the_next_reads_and_written_again_when_not_reported():
    rig = Rig()
    rig.apply(GRID)
    rig.writes()
    rig.ha.instant = False
    rig.release()
    sent = rig.wrote()
    assert list(sent) == ['grid_charge', 'grid_charge_point_3', 'max_grid_charge_current', 'voltage_point_3',
                          'max_discharge_current']
    assert sent['grid_charge'] == 'Disabled' and sent['grid_charge_point_3'] is False and sent['max_grid_charge_current'] == 0
    assert rig.driver._releasing
    for seconds in (30, 119):
        rig.at(seconds=seconds)
        rig.read()
        assert rig.writes() == []
    rig.at(seconds=120)
    rig.read()
    assert rig.wrote() == sent, 'the read repeats what the inverter did not report'
    rig.ha.deliver()
    rig.at(seconds=130)
    rig.read()
    assert rig.writes() == [] and not rig.driver._releasing
    assert {key: rig.state(key) for key in AUTO_STATE} == AUTO_STATE
    assert rig.state('max_discharge_current') == '150'


def test_a_release_that_is_never_reported_becomes_one_notice_and_stops_after_the_repeats():
    rig = Rig()
    rig.apply(GRID)
    rig.writes()
    rig.ha.instant = False
    rig.release()
    sent = rig.wrote()
    for seconds in (120, 240, 360):
        rig.at(seconds=seconds)
        rig.read()
        assert rig.wrote() == sent
    rig.at(seconds=420)
    rig.read()
    assert rig.writes() == [] and notices(rig)
    rig.at(seconds=959)
    rig.read()
    assert rig.writes() == []


def test_a_new_command_ends_the_verification_of_an_earlier_release():
    rig = Rig(instant=False)
    rig.release()
    rig.writes()
    assert rig.driver._releasing
    rig.apply(GRID)
    assert not rig.driver._releasing


def test_shadow_mode_records_what_would_be_written_remembers_nothing_and_does_not_wait():
    ha = SolarAssistantHA()
    state = ShadowState({'battery'})
    scope = ScopedHardwareAdapter(AreaAdapter(ha, 'battery', state))
    driver = BATTERY_DRIVERS['solarassistant'](scope, parameters())
    scope.bind(driver.ids.values())
    driver._clock = lambda: NOW
    heard = driver.write_listener = Mock()
    for offset in (0, 1, 2):
        driver.apply(GRID, ha.states())
        state.close('battery', NOW + timedelta(seconds=offset), 'grid_charge')
    assert ha.writes == []
    assert driver._sent == {} and driver.unconfirmed == ()
    heard.assert_not_called()  # Nothing is written, so nothing is counted.
    assert driver.read_diagnostics['voltage_source'] == 'measured', 'the same voltage as live, computed the same way'
    last = state.last('battery')
    assert last['writes'][entity('grid_charge')] == 'Enabled' and last['writes'][entity('grid_charge_point_3')] == 'on'
    assert last['count'] == 3, 'the same command each cycle, counted once'
    driver.release(ha.states())
    driver.read(ha.states(), NOW)
    assert ha.writes == [] and not driver._releasing and notices_of(driver) == []


def notices_of(driver):
    return [item for item in driver.telemetry_status if item['code'] == 'plugin_operation_failed']


def test_window_change_during_a_grid_charge_moves_targets_and_switches_with_a_margin_at_the_border():
    rig = Rig()
    rig.at(minutes=30)                       # 12:30, window 3 (09:00 to 13:00)
    rig.apply(GRID)
    assert [rig.state(f'voltage_point_{n}') for n in range(1, 7)] == [str(IDLE_V)] * 2 + [str(CHARGE_V)] + [str(IDLE_V)] * 3
    assert [rig.state(f'grid_charge_point_{n}') for n in range(1, 7)] == ['off', 'off', 'on', 'off', 'off', 'off']
    rig.at(minutes=57)                       # five minutes before 13:00: the next window is set as well
    rig.apply(GRID)
    assert [rig.state(f'grid_charge_point_{n}') for n in range(3, 5)] == ['on', 'on']
    assert rig.state('voltage_point_4') == str(CHARGE_V)
    rig.at(minutes=61)                       # 13:01: window 4, the last one is still inside the margin
    rig.apply(GRID)
    assert [rig.state(f'grid_charge_point_{n}') for n in range(3, 5)] == ['on', 'on']
    rig.at(minutes=66)                       # 13:06: only window 4
    rig.apply(GRID)
    assert [rig.state(f'grid_charge_point_{n}') for n in range(3, 5)] == ['off', 'on']
    assert (rig.state('voltage_point_3'), rig.state('voltage_point_4')) == (str(IDLE_V), str(CHARGE_V))


def test_the_margin_is_a_setting_and_the_window_before_the_first_start_is_the_last_of_the_day():
    rig = Rig(window_margin_min=0)
    rig.at(minutes=57)
    rig.apply(GRID)
    assert rig.state('grid_charge_point_4') == 'off'
    rig = Rig()
    rig.at(hours=-11, minutes=-30)           # 00:30: still the window that started at 21:00
    rig.apply(GRID)
    assert rig.state('grid_charge_point_6') == 'on' and rig.state('grid_charge_point_1') == 'off'
    rig = Rig(window_times='06:00,08:00,10:00,12:00,14:00,16:00')   # not the default clock times
    rig.at(minutes=30)                       # 12:30: window 4, no border near
    rig.apply(GRID)
    assert [rig.state(f'grid_charge_point_{n}') for n in range(1, 7)] == ['off', 'off', 'off', 'on', 'off', 'off']


# Conversion of watt to ampere --------------------------------------------------------------------
@pytest.mark.parametrize('watts,volts,expected', [
    (0, 50, 0), (49.9, 50, 0), (50, 50, 1), (74.9, 50, 1), (100, 50, 2), (5000, 50, 100),
    (7500, 50, 150), (7500.1, 50, 150), (1000000, 50, 150), (4000, 40, 100)])
def test_watt_is_divided_by_the_battery_voltage_rounded_down_to_whole_ampere_and_kept_between_zero_and_the_maximum(watts, volts, expected):
    rig = Rig(battery_nominal_voltage=volts)
    rig.ha.rows['sensor.test_battery_voltage']['state'] = str(volts)
    rig.apply(BatteryCommand('limits', watts, watts))
    for setting in ('max_charge_current', 'max_discharge_current'):
        assert int(float(rig.state(setting))) == expected and rig.state(setting) in (str(expected), str(expected) + '.0')


def test_the_nominal_voltage_replaces_a_stale_or_implausible_measurement_and_an_own_maximum_caps_the_current():
    rig = Rig(battery_nominal_voltage=40)
    rig.ha.rows['sensor.test_battery_voltage']['last_reported'] = (NOW - timedelta(minutes=40)).isoformat()   # older than 30 min
    rig.apply(BatteryCommand('limits', 2000, 0))
    assert rig.state('max_charge_current') == '50' and rig.driver.read_diagnostics['voltage_source'] == 'nominal'
    rig = Rig(battery_nominal_voltage=40)
    rig.ha.rows['sensor.test_battery_voltage']['state'] = '5'          # not plausible
    rig.apply(BatteryCommand('limits', 2000, 0))
    assert rig.state('max_charge_current') == '50'
    rig = Rig(max_current_a=60)
    rig.apply(BatteryCommand('limits', 1000000, 0))
    assert rig.state('max_charge_current') == '60'


def test_a_support_discharge_is_rounded_up_so_the_requirement_is_met_and_refused_when_out_of_reach():
    rig = Rig()
    rig.ha.rows['sensor.test_battery_voltage']['state'] = '52'
    rig.apply(BatteryCommand('limits', 0, 3000, required_discharge_w=3000))
    assert rig.state('max_discharge_current') == '58'
    with pytest.raises(ValueError):
        rig.apply(BatteryCommand('limits', 0, 9000, required_discharge_w=9000))


def test_the_grid_charge_current_is_the_charge_power_divided_by_the_efficiency_and_the_voltage():
    rig = Rig()
    rig.apply(BatteryCommand('grid_charge', 4650, 0))
    assert rig.state('max_grid_charge_current') == '100'
    assert rig.state('max_charge_current') == '150', 'the grid current caps the whole charge, the PV share included'
    assert rig.state('max_discharge_current') == '0'
    rig.apply(BatteryCommand('grid_charge', 20000, 0))
    assert rig.state('max_grid_charge_current') == '150'
    # Less than one ampere: nothing is charged from the grid, the discharge stays blocked.
    rig = Rig()
    rig.apply(BatteryCommand('grid_charge', 40, 0))
    assert (rig.state('max_grid_charge_current'), rig.state('grid_charge'), rig.state('grid_charge_point_3')) == ('0', 'Disabled', 'off')
    assert rig.state('max_discharge_current') == '0'
    assert Rig(grid_to_battery_efficiency=1).driver.values['grid_to_battery_efficiency'] == 1


# One command after the other ---------------------------------------------------------------------
def test_limits_set_both_currents_and_leave_grid_charging_off():
    rig = Rig()
    rig.apply(BatteryCommand('limits', 2500, 1000))
    assert rig.wrote() == {'max_grid_charge_current': 0, 'max_charge_current': 50, 'max_discharge_current': 20}


def test_block_discharge_sets_the_discharge_current_to_zero_and_keeps_charging():
    rig = Rig()
    rig.apply(BatteryCommand('block_discharge', 3000, 800))
    assert rig.wrote() == {'max_grid_charge_current': 0, 'max_charge_current': 60, 'max_discharge_current': 0}


def test_grid_charge_sends_target_and_current_before_it_releases_the_charge():
    rig = Rig()
    rig.apply(GRID)
    wrote = rig.wrote()
    assert list(wrote) == ['voltage_point_3', 'max_grid_charge_current', 'max_discharge_current', 'grid_charge_point_3',
                          'grid_charge']
    assert wrote == {'voltage_point_3': CHARGE_V, 'max_grid_charge_current': 107, 'max_discharge_current': 0,
                     'grid_charge_point_3': True, 'grid_charge': 'Enabled'}
    rig.apply(GRID)
    assert rig.writes() == [], 'an unchanged command writes nothing'


def test_a_capacity_controlled_battery_gets_a_percentage_target():
    rig = Rig(voltage=False, target_control='capacity')
    rig.apply(GRID)
    assert rig.wrote()['capacity_point_3'] == 100
    rig.apply(BatteryCommand('limits', 0, 0))
    assert rig.state('capacity_point_3') == '10'
    rig = Rig(voltage=False, target_control='capacity', charge_target=90, idle_target=20)
    rig.apply(GRID)
    assert rig.state('capacity_point_3') == '90'
    rig.release()
    assert rig.state('capacity_point_3') == '20'


def test_grid_discharge_needs_the_permission_and_then_sets_the_selling_mode_after_the_current():
    with pytest.raises(UnsupportedFeature):
        Rig().apply(BatteryCommand('grid_discharge', 0, 2500))
    rig = Rig(grid_discharge_supported=True)
    rig.apply(BatteryCommand('grid_discharge', 0, 2500))
    assert rig.wrote() == {'max_grid_charge_current': 0, 'max_charge_current': 0, 'max_discharge_current': 50,
                           'work_mode': 'Selling first'}
    rig.apply(BatteryCommand('limits', 2500, 2500))
    # Back to normal: the work mode first, then the currents.
    assert list(rig.wrote()) == ['work_mode', 'max_charge_current']
    assert rig.state('work_mode') == 'Zero export to CT'


def test_without_a_work_mode_entity_there_is_no_grid_discharge():
    rig = Rig(grid_discharge_supported=True)
    assert rig.driver.features.grid_discharge
    parameters_ = parameters(grid_discharge_supported=True)
    del parameters_['setting_entities']['work_mode']
    driver = BATTERY_DRIVERS['solarassistant'](rig.scope, parameters_)
    assert not driver.features.grid_discharge


def test_release_is_the_basic_state_with_no_grid_charge_rest_targets_and_the_normal_work_mode():
    rig = Rig(solar_export_when_full='enabled')
    rig.apply(GRID)
    rig.ha.rows[entity('work_mode')]['state'] = 'Selling first'
    rig.ha.rows[entity('max_charge_current')]['state'] = '20'
    rig.writes()
    rig.release()
    # The export flag was already written with the grid charge; the currents come last (block first, then loosen).
    assert list(rig.wrote()) == ['grid_charge', 'grid_charge_point_3', 'max_grid_charge_current', 'voltage_point_3',
                                 'work_mode', 'max_charge_current', 'max_discharge_current']
    assert rig.state('work_mode') == 'Zero export to CT' and rig.state('solar_export_when_battery_full') == 'Enabled'
    assert rig.state('max_charge_current') == '150' and rig.state('max_discharge_current') == '150'
    assert all(rig.state(f'grid_charge_point_{n}') == 'off' for n in range(1, 7))
    rig.release()
    assert rig.writes() == []


def test_the_power_export_of_the_pv_follows_its_setting_only_when_it_is_set():
    rig = Rig()
    rig.apply(BatteryCommand('limits', 1000, 1000))
    assert 'solar_export_when_battery_full' not in rig.wrote()
    rig = Rig(solar_export_when_full='disabled')
    rig.ha.rows[entity('solar_export_when_battery_full')]['state'] = 'Enabled'
    rig.apply(BatteryCommand('limits', 1000, 1000))
    assert rig.state('solar_export_when_battery_full') == 'Disabled'


def test_a_power_limit_is_the_largest_current_times_the_voltage():
    rig = Rig()
    assert rig.driver.power_limits(rig.ha.states()) == (7500, 7500)
    assert Rig(control_enabled=False).driver.power_limits({}) is None


# Reading -----------------------------------------------------------------------------------------
def test_reading_splits_the_signed_power_and_takes_any_chosen_sensor_as_the_state_of_charge():
    rig = Rig(soc='sensor.own_counter')
    rig.ha.rows['sensor.own_counter'] = {'state': '55', 'attributes': {'unit_of_measurement': '%'},
                                          'last_reported': NOW.isoformat()}
    rig.ha.rows['sensor.test_battery_power']['state'] = '-1500'
    reading = rig.read()
    assert (reading.soc, reading.charge, reading.discharge) == (55, 0, 1500)
    rig.ha.rows['sensor.test_battery_power']['state'] = '800'
    assert (rig.read().charge, rig.read().discharge) == (800, 0)
    reversed_ = Rig(battery_power_sign='discharging_positive')
    reversed_.ha.rows['sensor.test_battery_power']['state'] = '800'
    assert (reversed_.read().charge, reversed_.read().discharge) == (0, 800)
    rig.at(minutes=10)
    rig.ha.rows['sensor.test_battery_power']['last_reported'] = (NOW - timedelta(minutes=10)).isoformat()
    assert rig.read().charge is None, 'a stale power is no reading'


# Configuration -----------------------------------------------------------------------------------
def build(**extra):
    return BATTERY_DRIVERS['solarassistant'](SolarAssistantHA(), parameters(**extra))


def test_a_controlled_storage_needs_the_currents_and_the_targets_of_its_kind_of_control():
    for missing in ('max_charge_current', 'max_discharge_current', 'max_grid_charge_current', 'voltage_point_4'):
        mapped = parameters()['setting_entities']
        del mapped[missing]
        with pytest.raises(PluginParameterError) as error:
            build(setting_entities=mapped)
        assert error.value.parameter == 'setting_entities'
    # Capacity targets are not asked for while the control is by voltage, and the other way round.
    mapped = {key: value for key, value in parameters()['setting_entities'].items() if not key.startswith('voltage_point')}
    with pytest.raises(PluginParameterError):
        build(setting_entities=mapped)
    # Measured only: no setting is needed.
    driver = build(control_enabled=False, setting_entities={})
    assert not any((driver.features.charge_limit, driver.features.discharge_limit, driver.features.grid_charge,
                    driver.features.grid_discharge))
    with pytest.raises(UnsupportedFeature):
        driver.apply(BatteryCommand('limits', 1, 1), {})


def test_a_setting_entity_of_the_wrong_kind_or_name_or_used_twice_is_refused():
    for change in ({'max_charge_current': 'select.test_inverter_max_charge_current'},
                   {'max_charge_current': 'number.Wrong Name'}, {'unknown_setting': 'number.x'},
                   {'max_charge_current': entity('max_discharge_current')}):
        with pytest.raises(PluginParameterError) as error:
            build(setting_entities={**parameters()['setting_entities'], **change})
        assert error.value.parameter == 'setting_entities'


def test_the_window_switches_come_all_six_or_none_and_grid_charging_needs_one_way_to_switch_it():
    mapped = parameters()['setting_entities']
    partial = {key: value for key, value in mapped.items() if key != 'grid_charge_point_2'}
    with pytest.raises(PluginParameterError):
        build(setting_entities=partial)
    without = {key: value for key, value in mapped.items() if not key.startswith('grid_charge_point')}
    assert build(setting_entities=without).features.grid_charge
    neither = {key: value for key, value in without.items() if key != 'grid_charge'}
    driver = build(setting_entities=neither)
    assert driver.features.charge_limit and not driver.features.grid_charge


@pytest.mark.parametrize('change', [
    {'window_times': '01:00,05:00'}, {'window_times': '01:00,05:00,09:00,13:00,17:00,25:00'},
    {'window_times': '01:00,05:00,09:00,13:00,17:00,17:00'}, {'window_times': '1,2,3,4,5,6'},
    {'charge_target': 47}, {'idle_target': 56}, {'charge_target': 5000}, {'target_control': 'capacity', 'charge_target': 101},
    {'window_margin_min': 31}, {'grid_to_battery_efficiency': .2}, {'grid_to_battery_efficiency': 1.1},
    {'battery_nominal_voltage': 3}, {'readback_timeout_s': 5}, {'current_step_a': 0},
    {'current_step_percent': 51}, {'current_step_percent': -1}, {'voltage_max_age_s': 59}, {'voltage_max_age_s': 21601}, {'max_current_a': 0}, {'normal_work_mode': 'Bad\nMode'}])
def test_invalid_numbers_times_and_targets_are_refused_with_their_field(change):
    with pytest.raises(PluginParameterError) as error:
        build(**change)
    assert error.value.parameter in change or error.value.parameter == 'charge_target'


def test_the_storage_exposes_every_entity_it_uses_so_that_no_other_device_can_share_it():
    driver = build()
    assert driver.ids['mode'] == entity('max_charge_current') and driver.ids['charge_power'] == ''
    assert {entity(key) for key in parameters()['setting_entities']} <= set(driver.ids.values())
    assert driver.writes_via_home_assistant is True


def test_the_scoped_adapter_passes_the_time_zone_on_and_knows_none_without_one():
    rig = Rig()
    assert rig.scope.time_zone is rig.ha.time_zone
    assert ScopedHardwareAdapter(Mock(spec=[])).time_zone is None


# Saving writes: the inverter keeps every written setting in flash memory -----------------------------
def amps(rig):
    return {setting: float(rig.state(setting)) for setting in ('max_charge_current', 'max_discharge_current')}


def set_voltage(rig, volts):
    rig.ha.rows['sensor.test_battery_voltage']['state'] = str(volts)


def test_a_voltage_drifting_over_a_rounding_border_does_not_rewrite_the_currents_every_cycle():
    rig = Rig()
    command = BatteryCommand('limits', 3000, 3000)
    set_voltage(rig, 51.0)                    # 58.8 A: 58
    rig.apply(command)
    first = rig.wrote()
    assert first['max_charge_current'] == 58 and first['max_discharge_current'] == 58
    for cycle in range(1, 24 * 3600 // 20):   # 24 hours of control cycles on either side of the border at 50.85 V
        rig.at(seconds=cycle * 20)
        set_voltage(rig, 50.8 if cycle % 2 else 51.0)
        rig.apply(command)
        assert rig.writes() == [], f'rewritten in cycle {cycle}'
    assert amps(rig) == {'max_charge_current': 58, 'max_discharge_current': 58}


def test_a_current_is_written_when_it_differs_by_a_step_and_the_step_is_a_setting():
    # 3000 W at 51 V: 58 A. Step: the larger of 2 A and 5 % of the wanted value (2.9 A at 58 A).
    rig = Rig()
    set_voltage(rig, 51.0)
    rig.apply(BatteryCommand('limits', 3000, 3000))
    rig.writes()
    for watts, written in ((3100, False), (2900, False), (3200, True), (3300, False), (2800, True)):
        rig.apply(BatteryCommand('limits', watts, watts))
        assert bool(rig.writes()) is written, watts
    # With 1 A and 0 % every change of one ampere is written, as it would be without saving.
    rig = Rig(current_step_a=1, current_step_percent=0)
    set_voltage(rig, 50.0)
    rig.apply(BatteryCommand('limits', 3000, 3000))
    rig.writes()
    rig.apply(BatteryCommand('limits', 3050, 3050))
    assert rig.wrote() == {'max_charge_current': 61, 'max_discharge_current': 61}
    # A larger percentage keeps a bigger swing: 10 % of 100 A is 10 A.
    rig = Rig(current_step_percent=10)
    set_voltage(rig, 50.0)
    rig.apply(BatteryCommand('limits', 5000, 5000))
    rig.writes()
    rig.apply(BatteryCommand('limits', 4600, 4600))
    assert rig.writes() == []
    rig.apply(BatteryCommand('limits', 4400, 4400))
    assert rig.wrote() == {'max_charge_current': 88, 'max_discharge_current': 88}


def test_zero_ampere_and_the_maximum_are_written_at_once_even_when_close_to_the_reported_value():
    rig = Rig()
    set_voltage(rig, 50.0)
    rig.ha.rows[entity('max_discharge_current')]['state'] = '1'
    rig.apply(BatteryCommand('block_discharge', 3000, 0))
    assert rig.wrote()['max_discharge_current'] == 0
    # The maximum: 149 A of 150 A is left alone for a limit, but not when the limit is the maximum itself.
    rig = Rig()
    rig.ha.rows[entity('max_charge_current')]['state'] = '149'
    rig.apply(BatteryCommand('limits', 1000000, 0))
    assert rig.wrote()['max_charge_current'] == 150
    # Below the maximum a close value stays: 3 A less than the wanted 58 A is 2.9 A at most.
    rig = Rig()
    set_voltage(rig, 51.0)
    rig.ha.rows[entity('max_charge_current')]['state'] = '56'
    rig.apply(BatteryCommand('limits', 3000, 0))
    assert 'max_charge_current' not in rig.wrote()


def test_a_reported_zero_never_stands_for_a_small_wanted_current():
    # 75 W at 50 V: 1 A. Within the step of 2 A, but 0 A blocks discharging, so it is written.
    rig = Rig()
    set_voltage(rig, 50.0)
    rig.ha.rows[entity('max_discharge_current')]['state'] = '0'
    rig.apply(BatteryCommand('limits', 3000, 75))
    assert rig.wrote()['max_discharge_current'] == 1
    # A reported 1 A stands for a wanted 2 A (100 W): no write.
    rig = Rig()
    set_voltage(rig, 50.0)
    rig.ha.rows[entity('max_discharge_current')]['state'] = '1'
    rig.apply(BatteryCommand('limits', 3000, 100))
    assert 'max_discharge_current' not in rig.wrote()

def test_a_release_writes_the_maximum_and_zero_grid_current_whatever_the_reported_values_are():
    rig = Rig()
    rig.ha.rows[entity('max_charge_current')]['state'] = '149'
    rig.ha.rows[entity('max_discharge_current')]['state'] = '148'
    rig.ha.rows[entity('max_grid_charge_current')]['state'] = '1'
    rig.release()
    wrote = rig.wrote()
    assert (wrote['max_charge_current'], wrote['max_discharge_current'], wrote['max_grid_charge_current']) == (150, 150, 0)


def test_a_current_that_a_support_discharge_needs_is_never_left_below_it():
    # 3000 W at 52 V: 57 A as a limit, but 58 A when the requirement of 3000 W must be met.
    rig = Rig()
    set_voltage(rig, 52.0)
    rig.ha.rows[entity('max_discharge_current')]['state'] = '56'
    rig.apply(BatteryCommand('limits', 0, 3000))
    assert 'max_discharge_current' not in rig.wrote(), 'one ampere below a limit is within the step'
    rig.apply(BatteryCommand('limits', 0, 3000, required_discharge_w=3000))
    assert rig.wrote()['max_discharge_current'] == 58, 'below what the requirement needs: written at once'
    # Above it, inside the step, it is left alone; a larger value than needed is no harm.
    rig.ha.rows[entity('max_discharge_current')]['state'] = '60'
    rig.apply(BatteryCommand('limits', 0, 3000, required_discharge_w=3000))
    assert rig.writes() == []
    rig.ha.rows[entity('max_discharge_current')]['state'] = '57'
    rig.apply(BatteryCommand('limits', 0, 3000, required_discharge_w=3000))
    assert rig.wrote() == {'max_discharge_current': 58}


def test_a_current_that_is_reported_as_no_number_is_written():
    rig = Rig()
    set_voltage(rig, 51.0)
    rig.ha.rows[entity('max_charge_current')]['state'] = 'not a number'
    rig.apply(BatteryCommand('limits', 3000, 3000))
    assert rig.wrote()['max_charge_current'] == 58


def test_a_reported_current_above_the_own_cap_of_the_user_is_written_down_to_it():
    rig = Rig(max_current_a=60)
    set_voltage(rig, 51.0)
    rig.ha.rows[entity('max_charge_current')]['state'] = '61'        # the entity allows 150 A, the user's cap is 60 A
    rig.apply(BatteryCommand('limits', 3000, 0))                     # 58 A wanted: 61 is not within the cap
    assert rig.wrote()['max_charge_current'] == 58
    rig.ha.rows[entity('max_charge_current')]['state'] = '60'
    rig.apply(BatteryCommand('limits', 3000, 0))
    assert 'max_charge_current' not in rig.wrote(), '60 A is the cap itself and within the step'


def test_a_value_on_its_way_stands_for_a_wanted_current_within_the_step():
    rig = Rig(instant=False)
    set_voltage(rig, 51.0)
    rig.apply(BatteryCommand('limits', 3000, 0))
    assert rig.wrote()['max_charge_current'] == 58
    rig.at(seconds=20)
    rig.apply(BatteryCommand('limits', 3100, 0))                     # 60 A: within the step of the 58 A on their way
    assert rig.writes() == []
    rig.at(seconds=40)
    rig.apply(BatteryCommand('limits', 3300, 0))                     # 64 A: a new value, written at once
    assert rig.wrote()['max_charge_current'] == 64


def test_an_unconfirmed_value_costs_a_bounded_number_of_writes_in_a_day_not_one_every_ten_minutes():
    rig = Rig(instant=False)
    command = BatteryCommand('limits', 3000, 3000)
    count = 0
    for cycle in range(24 * 3600 // 20):
        rig.at(seconds=cycle * 20)
        set_voltage(rig, 51.0 + (.1 if cycle % 2 else 0))
        rig.apply(command)
        count += sum(1 for entity_id, _ in rig.writes() if entity_id == entity('max_charge_current'))
    # First write and three repeats within the first minutes, then once every six hours (6, 12 and 18 h):
    # 4 + 3. The old pause of ten minutes wrote 3 + 143 times.
    assert count == 7
    assert len(notices(rig)) == 1


def test_a_changed_wanted_value_is_written_at_once_after_the_repeats_have_ended():
    rig = Rig(instant=False)
    rig.apply(BatteryCommand('limits', 3000, 0))
    for seconds in (120, 240, 360, 480, 3600):
        rig.at(seconds=seconds)
        rig.apply(BatteryCommand('limits', 3000, 0))
    assert 'max_charge_current' in rig.driver.failing
    rig.writes()
    rig.at(seconds=3620)
    rig.apply(BatteryCommand('limits', 4000, 0))
    assert rig.wrote()['max_charge_current'] == 80
    # ... and that value gets its own repeats.
    rig.at(seconds=3620 + 120)
    rig.apply(BatteryCommand('limits', 4000, 0))
    assert rig.wrote()['max_charge_current'] == 80


def watched(rig, directory):
    """The write monitor listening to the plugin of ``rig``, with the clock of the rig."""
    source = WriteMonitor(directory / 'writes.sqlite3', lambda: rig.now)
    rig.driver.write_listener = source.watch('battery:primary', 'battery', None, rig.driver.info.identifier,
                                             rig.driver.write_durability)
    return source


def test_the_write_monitor_hears_every_write_by_the_name_of_its_setting(tmp_path):
    rig = Rig()
    source = watched(rig, tmp_path)
    set_voltage(rig, 51.0)
    rig.apply(BatteryCommand('limits', 3000, 3000))
    rig.apply(BatteryCommand('limits', 4000, 3000))
    rig.apply(GRID)
    counted = {setting: count for (_, setting), (count, _) in source.read()['hours'].items()}
    assert counted['max_charge_current'] == 3 and counted['max_discharge_current'] == 2 and counted['grid_charge'] == 1
    assert counted['max_grid_charge_current'] == 2, 'to zero for the limits, then the grid current of the charge'
    assert not any('test_inverter' in setting for setting in counted)
    assert 'writes' not in rig.driver.read_diagnostics, 'counted once, by the write monitor'


def test_a_current_that_flaps_all_day_is_logged_once_per_day(tmp_path, caplog):
    rig = Rig(current_step_a=1, current_step_percent=0)
    watched(rig, tmp_path)
    set_voltage(rig, 51.0)
    caplog.set_level(logging.WARNING)

    def flap():
        for index in range(60):
            rig.apply(BatteryCommand('limits', 3500 if index % 2 else 3000, 0))
        return [record.getMessage() for record in caplog.records if 'frequent_writes' in record.getMessage()]

    warnings = flap()
    assert len(warnings) == 1 and 'setting=max_charge_current' in warnings[0]
    assert 'test_inverter' not in warnings[0]
    rig.at(minutes=24 * 60)
    assert len(flap()) == 2


def test_a_normal_day_costs_a_few_dozen_writes_not_hundreds():
    _, writes = normal_day()
    # The same day cost 388 writes before saving (158 charge current, 131 discharge current, 93 grid charge
    # current, 6 for the night window and the release). Now only what the plan changes is written.
    assert sum(writes.values()) <= 60
    assert max(writes.values()) <= 24, 'a current is written about once an hour, as the plan changes'


# The battery voltage of a sensor that reports only when its value changes -------------------------------
def silence(rig, seconds):
    """The voltage sensor last reported ``seconds`` ago (its value stays what it was)."""
    rig.ha.rows['sensor.test_battery_voltage']['last_reported'] = (rig.now - timedelta(seconds=seconds)).isoformat()


def test_a_voltage_that_has_not_been_reported_for_ten_minutes_still_converts_the_limit():
    # 6500 W at 53.2 V are 122 A, at the nominal 48 V they would be 135 A, which is 11 % too much.
    rig = Rig()
    set_voltage(rig, 53.2)
    silence(rig, 600)
    rig.apply(BatteryCommand('limits', 6500, 6500))
    assert rig.wrote()['max_charge_current'] == 122
    assert rig.driver.read_diagnostics['voltage_source'] == 'measured'
    # Older than the age that is set, the nominal voltage applies as long as nothing was measured before.
    rig = Rig(voltage_max_age_s=300)
    set_voltage(rig, 53.2)
    silence(rig, 600)
    rig.apply(BatteryCommand('limits', 6500, 6500))
    assert rig.wrote()['max_charge_current'] == 135
    assert rig.driver.read_diagnostics['voltage_source'] == 'nominal'


def test_the_last_measured_voltage_goes_on_when_the_sensor_is_stale_unavailable_unknown_or_implausible():
    rig = Rig()
    command = BatteryCommand('limits', 6500, 6500)
    set_voltage(rig, 53.2)
    rig.apply(command)
    assert rig.wrote()['max_charge_current'] == 122
    for number, (state, unit) in enumerate((('53.2', 'V'), ('unavailable', 'V'), ('unknown', 'V'), ('5', 'V'),
                                             ('1200', 'V'), ('53.2', 'mV'), ('', 'V')), 1):
        rig.at(minutes=60 * number)
        row = rig.ha.rows['sensor.test_battery_voltage']
        row['state'], row['attributes']['unit_of_measurement'] = state, unit
        if state == '53.2' and unit == 'V':
            silence(rig, 3600)                                   # reported an hour ago, not changed since
        rig.apply(command)
        assert rig.writes() == [], f'{state} {unit}'
        assert rig.driver.read_diagnostics['voltage_source'] == 'held'
    # The sensor reports again: another voltage is a real change, not a switch of the source.
    rig.at(minutes=600)
    row = rig.ha.rows['sensor.test_battery_voltage']
    row['state'], row['attributes']['unit_of_measurement'] = '48.0', 'V'
    rig.apply(command)
    assert rig.wrote()['max_charge_current'] == 135 and rig.driver.read_diagnostics['voltage_source'] == 'measured'


def test_the_nominal_voltage_applies_before_the_first_measurement_and_after_a_week_without_one():
    rig = Rig(battery_nominal_voltage=48)
    set_voltage(rig, 'unavailable')
    rig.apply(BatteryCommand('limits', 6000, 0))
    assert rig.wrote()['max_charge_current'] == 125 and rig.driver.read_diagnostics['voltage_source'] == 'nominal'
    set_voltage(rig, 53.2)
    rig.at(minutes=1)
    rig.apply(BatteryCommand('limits', 6000, 0))
    assert rig.wrote()['max_charge_current'] == 112 and rig.driver.read_diagnostics['voltage_source'] == 'measured'
    set_voltage(rig, 'unavailable')
    rig.at(days=6)
    rig.apply(BatteryCommand('limits', 6000, 0))
    assert rig.writes() == [] and rig.driver.read_diagnostics['voltage_source'] == 'held'
    rig.at(days=8)
    rig.apply(BatteryCommand('limits', 6000, 0))
    assert rig.wrote()['max_charge_current'] == 125 and rig.driver.read_diagnostics['voltage_source'] == 'nominal'


def test_a_voltage_sensor_that_reports_only_on_change_causes_no_flutter_in_24_hours():
    # Updates minutes apart, plateaus of more than half an hour and three periods of "unavailable".
    rig, writes, sources = reporting_on_change_day()
    # Before the voltage was held, the same day cost 257 writes (128 charge current, 128 discharge current, 1 grid
    # charge current): the source changed with every update between the measured and the nominal voltage.
    assert sum(writes.values()) == 3, 'only the first write of the currents and the grid current to 0 A'
    assert sources['nominal'] == 0 and sources['held'] > 0 and sources['measured'] > 0


def test_the_switch_to_the_held_voltage_alone_writes_nothing():
    rig = Rig()
    command = BatteryCommand('limits', 6500, 6500)
    set_voltage(rig, 53.2)
    rig.apply(command)
    rig.writes()
    rig.at(minutes=31)
    silence(rig, 31 * 60)
    rig.apply(command)
    assert rig.driver.read_diagnostics['voltage_source'] == 'held' and rig.writes() == []


# Export block (export_allowed False) ---------------------------------------------------------------
BLOCKED = BatteryCommand('limits', 1000, 1000, export_allowed=False)
FREE = BatteryCommand('limits', 1000, 1000)
SELECT = 'solar_export_when_battery_full'


def test_export_control_needs_control_and_the_pv_export_select():
    assert Rig().driver.features.export_control is True
    assert Rig(control_enabled=False).driver.features.export_control is False
    mapped = parameters()
    del mapped['setting_entities'][SELECT]
    assert BATTERY_DRIVERS['solarassistant'](Mock(), mapped).features.export_control is False


def test_a_block_disables_the_pv_export_and_the_end_brings_back_what_was_seen_before_it():
    rig = Rig()
    rig.ha.rows[entity(SELECT)]['state'] = 'Enabled'
    rig.apply(FREE)
    assert SELECT not in rig.wrote()
    rig.apply(BLOCKED)
    assert rig.wrote()[SELECT] == 'Disabled'
    rig.apply(BLOCKED)
    assert SELECT not in rig.wrote(), 'constant targets cost no further write'
    rig.apply(FREE)
    assert rig.wrote()[SELECT] == 'Enabled'
    rig.apply(FREE)
    assert SELECT not in rig.wrote() and rig.driver._export_memory is None


def test_the_option_decides_the_end_of_a_block_and_a_restart_in_the_middle_leaves_the_select_alone():
    rig = Rig(solar_export_when_full='enabled')
    rig.ha.rows[entity(SELECT)]['state'] = 'Enabled'
    rig.apply(BLOCKED)
    assert rig.wrote()[SELECT] == 'Disabled'
    rig.apply(FREE)
    assert rig.wrote()[SELECT] == 'Enabled'
    restarted = Rig()
    restarted.ha.rows[entity(SELECT)]['state'] = 'Enabled'
    restarted.apply(BLOCKED)
    restarted.writes()
    restarted.driver._export_memory = None
    restarted.apply(FREE)
    assert SELECT not in restarted.wrote() and restarted.state(SELECT) == 'Disabled'


def test_a_slow_inverter_gets_the_restore_even_when_the_block_ends_before_it_reported_the_disable():
    rig = Rig(instant=False)
    rig.ha.rows[entity(SELECT)]['state'] = 'Enabled'
    rig.apply(BLOCKED)
    assert rig.wrote()[SELECT] == 'Disabled'
    rig.at(seconds=20)
    rig.apply(FREE)
    assert rig.wrote()[SELECT] == 'Enabled'


def test_a_release_restores_the_remembered_value():
    rig = Rig()
    rig.ha.rows[entity(SELECT)]['state'] = 'Enabled'
    rig.apply(BLOCKED)
    rig.wrote()
    rig.release()
    assert rig.wrote()[SELECT] == 'Enabled'


@pytest.mark.parametrize('normal, options, expected', [
    ('Zero export to CT', None, 'Zero export to CT'),
    ('Zero export to Load', None, 'Zero export to Load'),
    ('Selling first', None, 'Zero export to CT'),
    ('Selling first', ['Selling first', 'Zero export to Load'], 'Zero export to Load')])
def test_a_block_needs_a_zero_export_work_mode(normal, options, expected):
    rig = Rig(normal_work_mode=normal)
    row = rig.ha.rows[entity('work_mode')]
    row['state'] = 'Selling first'
    if options:
        row['attributes']['options'] = options
    rig.apply(BLOCKED)
    assert rig.wrote()['work_mode'] == expected


def test_without_any_zero_export_work_mode_the_block_is_refused():
    rig = Rig(normal_work_mode='Selling first')
    rig.ha.rows[entity('work_mode')]['attributes']['options'] = ['Selling first', 'Load first']
    with pytest.raises(Exception):
        rig.apply(BLOCKED)
    assert rig.writes() == []


def test_shadow_mode_records_a_block_and_remembers_nothing():
    rig = Rig()
    rig.ha.shadow = True
    rig.apply(BLOCKED)
    assert rig.driver._export_memory is None


def test_a_block_that_starts_on_a_select_value_outside_its_options_restores_nothing_afterwards():
    rig = Rig()
    rig.ha.rows[entity(SELECT)]['state'] = 'Partly'
    rig.apply(BLOCKED)
    assert rig.driver._export_memory is None
    rig.writes()
    rig.ha.rows[entity(SELECT)]['state'] = 'Disabled'
    rig.apply(FREE)
    assert SELECT not in rig.wrote()
