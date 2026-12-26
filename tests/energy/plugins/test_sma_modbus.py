"""SMA inverters and storages: register profile over a local Modbus TCP emulator."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import sma_modbus
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusError
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, BatteryNameplate, UnsupportedFeature
from custom_components.eos_energiezentrale.energy.sdk.failures import GridChargeUnavailable, PluginParameterError

from helpers.common import NOW
from helpers.sma_modbus import HYBRID, NAN, PV, STATUS_NAN, STORAGE, UNSIGNED_NAN, sma


def watts(value):
    return {key: item.value for key, item in value.measurements.items()}


def asked(server, address):
    return sum(1 for _, start, _ in server.requests if start == address)


def test_a_hybrid_inverter_reports_battery_pv_grid_ac_and_house():
    with sma({**HYBRID, 30775: 2500, 30865: 300, 30867: 0, 31393: 0, 31395: 1700}) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (40, 0, 1700)
        assert watts(value) == {'solar': 800, 'inverter_ac': 2500, 'grid': 300, 'house_total': 2800}
        assert value.soc_sample == NOW and all(item.sample == NOW for item in value.measurements.values())
        assert {function for function, _, _ in server.requests} == {3} and not driver._source_problems


def test_charging_and_export_keep_canonical_signs_and_a_small_negative_house_sum_is_zero():
    with sma() as (driver, _):
        value = driver.read({}, NOW)
        assert (value.charge, value.discharge) == (850, 0)
        assert watts(value) == {'solar': 800, 'inverter_ac': -50, 'grid': -10, 'house_total': 0}


def test_an_implausible_house_sum_is_reported_not_shown():
    with sma({**HYBRID, 30867: 900}) as (driver, _):
        value = driver.read({}, NOW)
        assert watts(value)['house_total'] is None and watts(value)['grid'] == -900
        assert driver._source_problems['house_total']['reason'] == 'out_of_range'


def test_a_third_pv_input_counts():
    with sma({**HYBRID, 30967: 500}) as (driver, _):
        assert watts(driver.read({}, NOW))['solar'] == 1300


def test_a_battery_inverter_has_no_pv_and_is_not_asked_for_strings():
    with sma(STORAGE) as (driver, server):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (60, 0, 1560)
        assert watts(value) == {'solar': 0, 'inverter_ac': 1500, 'grid': 200, 'house_total': 1700}
        assert asked(server, 30961) == 0


@pytest.mark.parametrize('profile,expected', [
    # Hybrid: battery current x voltage, because its AC power also contains PV.
    (HYBRID, (800, 0)),
    # Battery inverter: the AC power is the battery power.
    (STORAGE, (0, 1500))])
def test_battery_power_without_its_own_registers_comes_from_the_next_best_values(profile, expected):
    values = {key: value for key, value in profile.items() if key not in (31391, 31393, 31395)}
    with sma(values) as (driver, server):
        for _ in range(3):
            value = driver.read({}, NOW)
            assert (value.charge, value.discharge) == expected
        # A block the device does not know is asked once, not in every cycle.
        assert asked(server, 31391) == 1


@pytest.mark.parametrize('register,nan,missing', [
    (30845, UNSIGNED_NAN, {'battery_soc'}), (30775, NAN, {'inverter_ac', 'house_total'}),
    (30865, NAN, {'grid', 'house_total'})])
def test_a_value_the_device_does_not_have_is_missing_never_zero(register, nan, missing):
    with sma({**HYBRID, register: nan}) as (driver, _):
        value = driver.read({}, NOW)
        found = {**watts(value), 'battery_soc': value.soc, 'battery_charge': value.charge}
        assert {key for key, item in found.items() if item is None} == missing
        assert set(driver._source_problems) == missing


def test_a_battery_fault_hides_the_battery_but_not_the_pv():
    with sma({**HYBRID, 31391: 35}) as (driver, _):
        value = driver.read({}, NOW)
        assert (value.soc, value.charge, value.discharge) == (None, None, None)
        assert watts(value)['solar'] == 800


def test_a_failed_meter_request_keeps_battery_and_pv():
    with sma() as (driver, server):
        server.errors[30865] = 4
        value = driver.read({}, NOW)
        assert value.soc == 40 and watts(value)['grid'] is None and watts(value)['solar'] == 800
        assert driver._source_problems['grid']['address'] == 30865
        del server.errors[30865]
        assert watts(driver.read({}, NOW))['grid'] == -10


def test_a_pv_inverter_is_read_without_battery_registers():
    with sma(PV, 'inverter', grid=False) as (driver, server):
        assert watts(driver.read({}, NOW)) == {'solar': 1950, 'inverter_ac': 1900}
        assert not hasattr(driver, 'apply') and asked(server, 30843) == asked(server, 30865) == 0


@pytest.mark.parametrize('condition,expected', [(303, 0), (307, None), (STATUS_NAN, None)])
def test_a_pv_inverter_without_values_generates_nothing_only_when_it_is_off(condition, expected):
    night = {**PV, 30201: condition, 30773: NAN, 30775: NAN, 30961: NAN}
    with sma(night, 'inverter', grid=False) as (driver, _):
        assert watts(driver.read({}, NOW)) == {'solar': expected, 'inverter_ac': expected}


@pytest.mark.parametrize('kind,device_class', [('battery', 8001), ('battery', 8128), ('battery', STATUS_NAN),
                                               ('inverter', 8007)])
def test_another_kind_of_device_is_refused_before_its_values_are_read(kind, device_class):
    with sma({**HYBRID, 30051: device_class}, kind) as (driver, server):
        with pytest.raises(ModbusError) as failure: driver.read({}, NOW)
        assert failure.value.reason == 'device_identity'
        assert [address for _, address, _ in server.requests] == [30051]


def test_the_device_class_is_checked_again_only_long_after_a_reconnect():
    with sma() as (driver, server):
        driver.read({}, NOW)
        driver.client.close()
        driver.read({}, NOW)
        assert asked(server, 30051) == 1 and driver.client.opened == 2
        later = sma_modbus.monotonic() + sma_modbus.IDENTITY_RECHECK_S
        with patch.object(sma_modbus, 'monotonic', return_value=later):
            driver.read({}, NOW)
            assert asked(server, 30051) == 1  # The same connection stays verified.
            driver.client.close()
            driver.read({}, NOW)
        assert asked(server, 30051) == 2


def test_the_nameplate_says_size_powers_and_kind_of_inverter_and_writes_nothing():
    with sma({**HYBRID, 40187: 10000}) as (driver, server):
        assert driver.nameplate() == BatteryNameplate(10000, 10000, 10000, hybrid=True, grid_meter=True)
        assert server.writes == []
    # What the device does not say stays open.
    with sma({**STORAGE, 40187: UNSIGNED_NAN, 40191: 0, 30865: NAN, 30867: NAN}) as (driver, _):
        assert driver.nameplate() == BatteryNameplate(None, 3680, None, hybrid=False)
    # A meter that cannot be read right now does not hide the battery.
    with sma({**HYBRID, 40187: 10000}) as (driver, server):
        server.errors[30865] = 4
        assert driver.nameplate() == BatteryNameplate(10000, 10000, 10000, hybrid=True)
    # 0 W both ways may be an inverter without a meter.
    with sma({**{key: value for key, value in STORAGE.items() if key < 40000}, 30865: 0}) as (driver, _):
        assert driver.nameplate() == BatteryNameplate(hybrid=False)


def test_power_limits_come_from_the_battery_and_unknown_ones_are_not_guessed():
    with sma(STORAGE) as (driver, server):
        assert driver.power_limits({}) == driver.power_limits({}) == (3680, 3900)
        assert asked(server, 40189) == 1
    with sma({**STORAGE, 40189: UNSIGNED_NAN}) as (driver, _):
        assert driver.power_limits({}) is None
    with sma({key: value for key, value in STORAGE.items() if key < 40000}) as (driver, _):
        assert driver.power_limits({}) is None


@pytest.mark.parametrize('mode', ['limits', 'block_discharge', 'grid_charge', 'grid_discharge'])
def test_without_control_no_command_and_no_release_ever_writes(mode):
    with sma() as (driver, server):
        with pytest.raises(UnsupportedFeature): driver.apply(BatteryCommand(mode, 1000, 1000), {})
        driver.release({})
        assert server.requests == []


@contextmanager
def frozen_clock():
    """Stop the plugin clock; the yielded function moves it on by the given seconds."""
    now = [1000.0]

    def advance(seconds):
        now[0] += seconds
    with patch.object(sma_modbus, 'monotonic', side_effect=lambda: now[0]):
        yield advance


# End of a grid charge.
STOP = [(40151, 803), (40149, 0)]


def full(mode, charge, discharge):
    return [(40236, mode), (40793, 0), (40795, charge), (40797, 0), (40799, discharge), (40801, 0)]


@pytest.mark.parametrize('profile, mode, maximum', [(HYBRID, 1438, (10000, 10000)), (STORAGE, 2424, (3680, 3900))])
def test_limits_are_written_as_a_complete_set_within_the_maximum_of_the_battery(profile, mode, maximum):
    with sma(profile, remote_control=True) as (driver, server):
        driver.apply(BatteryCommand('limits', 2000.7, 1500), {})
        # A charge from before a restart ends first; then one setting alone finds out whether the device has them.
        assert server.writes == [*STOP, (40793, 0), *full(mode, 2000, 1500)]
        server.writes.clear()
        driver.apply(BatteryCommand('limits', 50000, 50000), {})
        assert server.writes == full(mode, *maximum)


def test_blocked_discharge_still_lets_the_battery_charge():
    with sma(remote_control=True) as (driver, server):
        driver.apply(BatteryCommand('block_discharge', 4000, 3000), {})
        assert server.writes[3:] == full(1438, 4000, 0)


def test_settings_are_renewed_before_the_device_drops_them_and_not_in_every_cycle():
    with sma(remote_control=True) as (driver, server), frozen_clock() as advance:
        command = BatteryCommand('limits', 2000, 1500)
        driver.apply(command, {})
        advance(sma_modbus.SETTLE_S)
        driver.apply(command, {})
        server.writes.clear()
        for _ in range(2):
            advance(sma_modbus.RENEW_S / 2 - 1)
            driver.apply(command, {})
        assert server.writes == [] and sma_modbus.RENEW_S <= 60 / 2
        advance(2)
        driver.apply(command, {})
        assert server.writes == full(1438, 2000, 1500)


def test_a_planned_grid_charge_is_refused_before_anything_is_written_unless_it_is_allowed():
    with sma(remote_control=True) as (driver, server):
        with pytest.raises(GridChargeUnavailable): driver.apply(BatteryCommand('grid_charge', 2000), {})
        with pytest.raises(UnsupportedFeature): driver.apply(BatteryCommand('grid_discharge', 0, 2000), {})
        assert server.writes == [] and getattr(driver, 'telemetry_status', []) == []


def test_release_hands_back_once_and_only_what_was_limited():
    with sma(remote_control=True) as (driver, server):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        server.writes.clear()
        driver.release({})
        assert server.writes == full(2424, 10000, 10000)
        driver.release({})
        assert len(server.writes) == 6


def test_a_failed_release_is_repeated():
    with sma(remote_control=True) as (driver, server):
        driver.apply(BatteryCommand('limits', 0, 0), {})
        server.errors[40799] = 4
        with pytest.raises(ModbusError): driver.release({})
        server.errors.clear()
        server.writes.clear()
        driver.release({})
        assert server.writes == full(2424, 10000, 10000)


def test_a_device_without_these_settings_is_left_unchanged():
    with sma(remote_control=True) as (driver, server):
        server.errors.update({40793: 2, 40151: 2})
        with pytest.raises(ModbusError) as raised: driver.apply(BatteryCommand('limits', 1000, 1000), {})
        assert (raised.value.reason, raised.value.exception_code) == ('rejected', 2)
        driver.release({})
        assert server.writes == []


def test_a_set_that_failed_half_way_is_written_again_completely():
    with sma(remote_control=True) as (driver, server):
        server.errors[40799] = 6
        command = BatteryCommand('limits', 1000, 1000)
        with pytest.raises(ModbusError): driver.apply(command, {})
        server.errors.clear()
        server.writes.clear()
        driver.apply(command, {})
        assert server.writes == full(1438, 1000, 1000)


def test_control_needs_the_power_limits_of_the_battery():
    with sma({**HYBRID, 40189: UNSIGNED_NAN}, remote_control=True) as (driver, server):
        with pytest.raises(ModbusError) as raised: driver.apply(BatteryCommand('limits', 1000, 1000), {})
        assert raised.value.reason == 'power_limits_invalid' and server.writes == []


def test_limits_without_effect_are_reported_but_a_brief_excess_is_not():
    with sma({**HYBRID, 31393: 0, 31395: 2000}, remote_control=True) as (driver, server), frozen_clock() as advance:
        command = BatteryCommand('block_discharge', 1000)

        def cycle(discharge, seconds):
            server.values[31395] = discharge
            driver.read({}, NOW)
            advance(seconds)
            driver.apply(command, {})
        driver.apply(command, {})
        cycle(2000, 30)
        # Within the margin the excess has ended; the next one counts from the start.
        cycle(sma_modbus.EFFECT_MARGIN_W, 10)
        cycle(2000, 30)
        cycle(2000, 29)
        server.writes.clear()
        with pytest.raises(ModbusError) as raised: cycle(2000, 1)
        assert raised.value.reason == 'readback_mismatch' and driver.connection.diagnostics['failure']['address'] == 31393
        # The next command is judged anew, a release always works.
        driver.apply(BatteryCommand('limits', 1000, 3000), {})
        driver.release({})
        assert server.writes[-6:] == full(2424, 10000, 10000)


def test_limits_that_change_a_little_in_each_cycle_do_not_hide_that_they_have_no_effect():
    with sma({**HYBRID, 31393: 3000}, remote_control=True) as (driver, server), frozen_clock() as advance:
        with pytest.raises(ModbusError) as raised:
            for second in range(sma_modbus.EFFECT_S + 2):
                driver.apply(BatteryCommand('limits', 1000 + 150 * (second % 2), 1000), {})
                driver.read({}, NOW)
                advance(1)
        assert raised.value.reason == 'readback_mismatch' and second == sma_modbus.EFFECT_S


def test_small_changes_of_a_limit_wait_for_the_renewal_but_0_w_counts_at_once():
    with sma(remote_control=True) as (driver, server), frozen_clock() as advance:
        for _ in range(2):
            driver.apply(BatteryCommand('limits', 2000, 50), {})
            advance(sma_modbus.SETTLE_S)
        server.writes.clear()
        driver.apply(BatteryCommand('limits', 2000 + sma_modbus.SETPOINT_STEP_W - 1, 50), {})
        assert server.writes == []
        driver.apply(BatteryCommand('limits', 2000, 0), {})
        assert server.writes == full(1438, 2000, 0)
        server.writes.clear()
        driver.apply(BatteryCommand('limits', 2050, 0), {})
        assert server.writes == []
        advance(sma_modbus.RENEW_S)
        driver.apply(BatteryCommand('limits', 2050, 0), {})
        assert server.writes == full(1438, 2050, 0)


def test_release_works_when_the_battery_no_longer_reports_its_limits():
    with sma(remote_control=True) as (driver, server), frozen_clock() as advance:
        driver.apply(BatteryCommand('limits', 0, 0), {})
        server.values.update({40189: UNSIGNED_NAN, 40191: 0})
        advance(sma_modbus.LIMITS_MAX_AGE_S)
        server.writes.clear()
        driver.release({})
        assert server.writes == full(2424, 10000, 10000)


def test_charging_beyond_the_limit_counts_as_well():
    with sma({**HYBRID, 31393: 3000}, remote_control=True) as (driver, _), frozen_clock() as advance:
        command = BatteryCommand('limits', 1000, 1000)
        driver.apply(command, {})
        driver.read({}, NOW)
        advance(sma_modbus.EFFECT_S)
        with pytest.raises(ModbusError): driver.apply(command, {})


def test_the_device_list_reads_an_sma_as_storage_and_grid_source():
    with sma({**HYBRID, 30775: 500}) as (_, server):
        site = DeviceSite(None, [{'id': 'sma', 'name': 'SMA', 'kind': 'battery', 'plugin': 'sma_modbus',
            'parameters': {'host': '127.0.0.1', 'port': server.server_address[1]}, 'charge_w': 5000,
            'discharge_w': 5000, 'capacity_wh': 10000, 'grid_source': True}])
        value = site.read({}, NOW)
        assert value.soc == 40 and watts(value)['house_total'] == 490
        assert not site.features.charge_limit and not site.features.grid_charge


def test_a_storage_group_holds_its_charge_when_one_may_not_charge_from_the_grid():
    # Without the repetition of limits after a start, so that every write in between is seen.
    with patch.object(sma_modbus, 'SETTLE_S', 0), sma(STORAGE) as (_, first), sma(STORAGE) as (_, second), \
            patch('custom_components.eos_energiezentrale.energy.control.devices.datetime') as clock:
        clock.now.return_value = NOW
        site = DeviceSite(None, [{'id': f'sma{number}', 'name': f'SMA {number}', 'kind': 'battery', 'plugin': 'sma_modbus',
            'parameters': {'host': '127.0.0.1', 'port': server.server_address[1], 'remote_control': True,
                           'grid_charge_supported': number == 1},
            'charge_w': 3000, 'discharge_w': 3000, 'capacity_wh': 10000} for number, server in enumerate((first, second))])
        hold = BatteryCommand('block_discharge', 3000, min_soc=10, max_soc=90)
        site.apply(hold, {})
        for server in (first, second): server.writes.clear()
        for _ in range(3):
            with pytest.raises(GridChargeUnavailable):
                site.apply(BatteryCommand('grid_charge', 3000, min_soc=10, max_soc=90), {})
            site.apply(hold, {})
        # Neither a release nor a neutral state in between: the discharge stays blocked.
        assert first.writes == second.writes == []
        site.close()


@pytest.mark.parametrize('parameters,field', [({'host': 'http://inverter'}, 'host'), ({'port': 0}, 'port'),
                                              ({'unit_id': 248}, 'unit_id')])
def test_invalid_connection_settings_name_their_field(parameters, field):
    with pytest.raises(PluginParameterError) as failure:
        BATTERY_DRIVERS['sma_modbus'](None, {'host': 'inverter.local', **parameters})
    assert failure.value.parameter == field


@pytest.mark.parametrize('values,expected', [
    (HYBRID, True), ({**HYBRID, 30845: UNSIGNED_NAN}, False), ({**HYBRID, 30851: UNSIGNED_NAN}, False),
    ({**HYBRID, 30851: 0}, False), ({key: value for key, value in HYBRID.items() if not 30843 <= key <= 30851}, False),
    (PV, False)])
def test_only_a_hybrid_with_a_battery_says_that_it_has_a_storage(values, expected):
    with sma(values, 'inverter') as (driver, server):
        assert driver.has_storage() is expected and not driver.client.connected
        assert {function for function, _, _ in server.requests} == {3}


def setpoint(watts):
    return [(40149, -watts & 0xFFFFFFFF), (40151, 802)]


def charger(values=HYBRID, **options):
    return sma(values, remote_control=True, grid_charge_supported=True, **options)


@pytest.mark.parametrize('profile', [HYBRID, STORAGE, {**HYBRID, 30773: NAN, 30961: NAN}])
def test_a_grid_charge_reaches_the_planned_battery_power_with_and_without_pv(profile):
    with charger(profile) as (driver, server):
        driver.apply(BatteryCommand('grid_charge', 3000), {})
        assert server.writes == setpoint(3000)
        assert driver.read({}, NOW).charge == 3000


def test_a_grid_charge_is_renewed_and_follows_the_plan_but_not_pv():
    with charger() as (driver, server), frozen_clock() as advance:
        command = BatteryCommand('grid_charge', 3000)
        driver.apply(command, {})
        server.writes.clear()
        server.values[30773] += 1000
        advance(sma_modbus.RENEW_S - 1)
        driver.apply(command, {})
        assert server.writes == []
        advance(1)
        driver.apply(command, {})
        assert server.writes == setpoint(3000)
        server.writes.clear()
        driver.apply(BatteryCommand('grid_charge', 3000 - sma_modbus.SETPOINT_STEP_W + 1), {})
        assert server.writes == []
        driver.apply(BatteryCommand('grid_charge', 2000), {})
        assert server.writes == setpoint(2000)
        server.writes.clear()
        driver.apply(BatteryCommand('grid_charge', 50000), {})
        assert server.writes == setpoint(10000)


def test_limits_and_a_grid_charge_are_never_in_effect_together():
    with charger() as (driver, server):
        driver.apply(BatteryCommand('limits', 2000, 1500), {})
        # A charge from before a restart ends first.
        assert server.writes == [*STOP, (40793, 0), *full(1438, 2000, 1500)]
        server.writes.clear()
        driver.apply(BatteryCommand('grid_charge', 3000), {})
        assert server.writes == full(2424, 10000, 10000) + setpoint(3000)
        server.writes.clear()
        driver.apply(BatteryCommand('block_discharge', 2000), {})
        assert server.writes == STOP + full(1438, 2000, 0)
        server.writes.clear()
        # Too little for the setpoint: PV may charge that much, discharging stays blocked.
        driver.apply(BatteryCommand('grid_charge', 50), {})
        assert server.writes == full(1438, 50, 0)


def test_limits_after_a_grid_charge_are_repeated_until_the_device_takes_them():
    """Measured: a Tripower Smart Energy ignores limits sent right after the end of a charge."""
    with charger() as (driver, server), frozen_clock() as advance:
        driver.apply(BatteryCommand('grid_charge', 3000), {})
        block = BatteryCommand('block_discharge', 5000)

        def written():
            server.writes.clear()
            driver.apply(block, {})
            return [value for address, value in server.writes if address == sma_modbus.MAX_DISCHARGE]
        assert written() == [0]
        for _ in range(2):
            advance(sma_modbus.SETTLE_S / 2)
            assert written() == [0]
        # From here on only the usual renewal.
        advance(sma_modbus.SETTLE_S / 2)
        assert written() == []
        advance(sma_modbus.RENEW_S)
        assert written() == [0]


@pytest.mark.parametrize('allowed', [True, False])
def test_limits_are_repeated_after_a_grid_charge_from_before_a_restart_as_well(allowed):
    with sma(remote_control=True, grid_charge_supported=allowed) as (driver, server), frozen_clock() as advance:
        repeated = []
        for _ in range(4):
            server.writes.clear()
            driver.apply(BatteryCommand('block_discharge', 5000), {})
            repeated.append((sma_modbus.MAX_DISCHARGE, 0) in server.writes)
            advance(sma_modbus.SETTLE_S / 2)
        assert repeated == [True, True, True, False]


def test_release_ends_a_grid_charge_and_repeats_a_failed_end():
    with charger() as (driver, server):
        driver.apply(BatteryCommand('grid_charge', 3000), {})
        server.writes.clear()
        server.errors[40151] = 4
        with pytest.raises(ModbusError): driver.release({})
        server.errors.clear()
        driver.release({})
        driver.release({})
        assert server.writes == STOP


def test_a_grid_charge_from_before_a_restart_is_ended_once():
    with charger() as (driver, server):
        driver.release({})
        driver.release({})
        assert server.writes == STOP
    with charger() as (driver, server):
        server.errors[40151] = 2
        driver.release({})
        server.errors.clear()
        driver.release({})
        assert server.writes == []


def test_a_leftover_grid_charge_ends_also_when_it_is_no_longer_allowed():
    with sma(remote_control=True) as (driver, server):
        driver.release({})
        driver.release({})
        assert server.writes == STOP
    # A device that refuses this precaution can still be limited.
    with sma(remote_control=True) as (driver, server):
        server.errors[40151] = 4
        driver.apply(BatteryCommand('block_discharge', 3000), {})
        assert server.writes == [(40793, 0), *full(1438, 3000, 0)]
    with charger() as (driver, server):
        server.errors[40151] = 4
        with pytest.raises(ModbusError): driver.apply(BatteryCommand('block_discharge', 3000), {})


def test_a_device_with_the_setpoint_but_without_its_switch_refuses_the_grid_charge():
    with charger() as (driver, server):
        server.errors[40151] = 2
        with pytest.raises(GridChargeUnavailable): driver.apply(BatteryCommand('grid_charge', 3000), {})
        assert not driver.grid_charge_available
        server.writes.clear()
        driver.apply(BatteryCommand('block_discharge', 3000), {})
        assert server.writes == [(40793, 0), *full(1438, 3000, 0)]


def test_a_start_without_an_answer_is_ended_as_well():
    with charger() as (driver, server):
        server.errors[40151] = 4
        with pytest.raises(ModbusError): driver.apply(BatteryCommand('grid_charge', 3000), {})
        server.errors.clear()
        server.writes.clear()
        driver.release({})
        assert server.writes == STOP


def test_a_device_without_the_setpoint_refuses_the_grid_charge_and_can_still_be_limited():
    with charger() as (driver, server):
        server.errors[40149] = 2
        with pytest.raises(GridChargeUnavailable): driver.apply(BatteryCommand('grid_charge', 3000), {})
        assert server.writes == []
        driver.apply(BatteryCommand('block_discharge', 3000), {})
        assert server.writes == [(40793, 0), *full(1438, 3000, 0)]


@pytest.mark.parametrize('reaction,values,seconds', [
    (-1, {}, sma_modbus.FIRST_CHARGE_S), (0, {31393: 0, 31395: 1000}, sma_modbus.FIRST_CHARGE_S),
    (0, {31393: 0}, sma_modbus.START_S), (0, {31393: 6000}, sma_modbus.EFFECT_S)])
def test_a_grid_charge_that_the_battery_does_not_follow_ends_and_is_tried_again_only_a_few_times(reaction, values, seconds):
    with charger({**HYBRID, **values}) as (driver, server), frozen_clock() as advance:
        server.reaction = reaction
        command = BatteryCommand('grid_charge', 3000)
        for attempt in range(sma_modbus.ATTEMPTS):
            driver.apply(command, {})
            driver.read({}, NOW)
            advance(seconds - 1)
            driver.read({}, NOW)
            driver.apply(command, {})
            server.writes.clear()
            advance(1)
            with pytest.raises(GridChargeUnavailable): driver.apply(command, {})
            assert server.writes == STOP and not driver.grid_charge_available
            advance(sma_modbus.RETRY_S - 1)
            with pytest.raises(GridChargeUnavailable): driver.apply(command, {})
            assert server.writes == STOP
            advance(1)
            assert driver.grid_charge_available == (attempt + 1 < sma_modbus.ATTEMPTS)
            server.values.update({31393: 0, 31395: 0, **values})
            driver.read({}, NOW)
        # Given up until the integration is reloaded.
        advance(10 * sma_modbus.RETRY_S)
        with pytest.raises(GridChargeUnavailable): driver.apply(command, {})


def test_a_battery_that_charged_and_then_discharges_ends_the_grid_charge_sooner_and_is_never_given_up():
    with charger() as (driver, server), frozen_clock() as advance:
        command = BatteryCommand('grid_charge', 3000)
        for _ in range(sma_modbus.ATTEMPTS + 1):
            driver.apply(command, {})
            driver.read({}, NOW)
            server.values.update({31393: 0, 31395: 1000})
            driver.read({}, NOW)
            advance(sma_modbus.WRONG_WAY_S - 1)
            driver.read({}, NOW)
            driver.apply(command, {})
            advance(1)
            with pytest.raises(GridChargeUnavailable): driver.apply(command, {})
            advance(sma_modbus.RETRY_S)
            assert driver.grid_charge_available


def test_only_failed_grid_charges_in_a_row_count():
    with charger() as (driver, server), frozen_clock() as advance:
        command = BatteryCommand('grid_charge', 3000)

        def fail():
            server.reaction = 0
            server.values.update({31393: 0, 31395: 0})
            driver.apply(command, {})
            driver.read({}, NOW)
            advance(sma_modbus.START_S)
            with pytest.raises(GridChargeUnavailable): driver.apply(command, {})
            advance(sma_modbus.RETRY_S)

        for _ in range(sma_modbus.ATTEMPTS - 1): fail()
        # A charge that works and ends normally starts the count again.
        driver.apply(command, {})
        server.values.update({31393: 3000, 31395: 0})
        driver.read({}, NOW)
        driver.apply(BatteryCommand('block_discharge', 3000), {})
        for _ in range(sma_modbus.ATTEMPTS - 1):
            fail()
            assert driver.grid_charge_available
        fail()
        assert not driver.grid_charge_available


def test_a_nearly_full_battery_may_stop_charging():
    with charger({**HYBRID, 30845: sma_modbus.FULL_SOC, 31393: 0}) as (driver, server), frozen_clock() as advance:
        server.reaction = 0
        command = BatteryCommand('grid_charge', 3000)
        driver.apply(command, {})
        driver.read({}, NOW)
        advance(sma_modbus.START_S)
        driver.apply(command, {})
        assert server.writes[-1] == (40151, 802)


@pytest.mark.parametrize('kind', ['battery', 'inverter'])
def test_closing_the_driver_ends_its_connection(kind):
    with sma(kind=kind) as (driver, _server):
        driver.read({}, NOW)
        assert driver.client.connected
        driver.close()
        assert not driver.client.connected
