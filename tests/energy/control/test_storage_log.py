"""The log shows what the storage is commanded and why planned grid charging is cut."""
import logging
import re
from datetime import timedelta
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.sdk import BatteryReading
from custom_components.eos_energiezentrale.energy.sdk.failures import GridChargeUnavailable
from helpers.common import NOW, instruction
from helpers.controller import FleetCase, case, definitions, reading  # noqa: F401 (fixture)


@pytest.fixture(autouse=True)
def info(caplog):
    caplog.set_level(logging.INFO, logger='custom_components.eos_energiezentrale')


def lines(caplog):
    """The fields of every storage line."""
    return [dict(re.findall(r'(\w+)=(\S+)', record.getMessage())) for record in caplog.records
            if record.getMessage().startswith('Storage control:')]


def cycle(case, seconds, house, charge=0, soc=50, mode='FORCED_CHARGE', **native):
    """``native``: fields of the storage instruction, which then belongs to an OHMRAKEL42 plan."""
    now = NOW + timedelta(seconds=seconds)
    case.ha.states.return_value = case.states(grid=house + charge, when=now)
    case.box.read.return_value = reading(sample=now)
    case.battery.read.return_value = BatteryReading(soc, charge, 0, charge_sample=now)
    case.eos.plan.return_value = {**({'id': 'plan-ohmrakel42@1'} if native else {}), 'generated_at': now.isoformat(),
                                  'instructions': [
        {**instruction(NOW - timedelta(minutes=5), mode, 1.), **native},
        {**instruction(NOW - timedelta(minutes=5), 'IDLE'), 'resource_id': 'ev1'}]}
    case.app.tick(now, seconds)


def test_an_uncut_grid_charge_is_logged_once(case, caplog):
    case.app.set_armed(True)
    for seconds in (0, 70, 140):
        cycle(case, seconds, 1000)
    assert lines(caplog) == [{'order': 'FORCED_CHARGE', 'mode': 'grid_charge', 'charge': 'allowed',
                              'discharge': 'blocked', 'cut': 'none', 'appliance_reserve': 'False', 'shadow': 'False'}]


def test_the_log_tells_the_import_limit_from_the_hold_time_after_it(case, caplog):
    case.app.set_armed(True)
    cycle(case, 0, 1000)
    charge = case.battery.apply.call_args.args[0].charge_w
    cycle(case, 70, 17250, charge)
    cycle(case, 140, 1000)
    assert [(line['mode'], line['charge'], line['cut']) for line in lines(caplog)] == [
        ('grid_charge', 'allowed', 'none'), ('limits', 'blocked', 'import_limit'),
        ('limits', 'blocked', 'import_limit_hold')]


def test_a_reserved_appliance_start_is_named_with_the_cut(case, caplog):
    case.app.set_armed(True)
    case.app.appliance_reserve_w = 17000
    cycle(case, 0, 1000)
    assert [(line['cut'], line['appliance_reserve']) for line in lines(caplog)] == [('import_limit', 'True')]


def test_a_full_storage_is_not_blamed_on_the_import_limit(case, caplog):
    case.app.set_armed(True)
    cycle(case, 0, 1000, soc=100)
    assert [(line['charge'], line['cut']) for line in lines(caplog)] == [('blocked', 'max_soc')]


def test_a_storage_refusing_the_grid_charge_is_named(case, caplog):
    case.app.set_armed(True)
    case.battery.apply.side_effect = lambda command, states: (
        (_ for _ in ()).throw(GridChargeUnavailable('refused')) if command.mode == 'grid_charge' else None)
    cycle(case, 0, 1000)
    assert [(line['mode'], line['cut']) for line in lines(caplog)] == [('block_discharge', 'refused_by_storage')]


@pytest.mark.parametrize('threshold', (None, 20000))
def test_a_grid_charge_for_which_eos_gives_no_power_is_named(case, caplog, threshold):
    case.app.set_armed(True)
    case.eos.solution.side_effect = OSError('no solution')  # The powers below stay.
    case.app.eos_powers = {'eos_grid_charge_w': 0}
    cycle(case, 0, 1000, peak_shaving_threshold_w=threshold)
    assert [(line['mode'], line['charge'], line['cut']) for line in lines(caplog)] == [
        ('limits', 'blocked', 'eos_grid_power')]


@pytest.mark.parametrize(('threshold', 'house', 'cut'),
                         ((3000, 1000, 'eos_threshold'), (3000, 5000, 'eos_threshold'), (20000, 1000, 'none')))
def test_the_threshold_of_eos_is_named_only_when_it_changes_the_command(case, caplog, threshold, house, cut):
    case.app.set_armed(True)
    cycle(case, 0, house, peak_shaving_threshold_w=threshold)
    assert [line['cut'] for line in lines(caplog)] == [cut]


def test_switching_control_off_logs_the_release_and_the_command_again_afterwards(case, caplog):
    case.app.set_armed(True)
    cycle(case, 0, 1000, mode='NON_EXPORT')
    case.app.set_armed(False)
    cycle(case, 70, 1000, mode='NON_EXPORT')
    case.app.set_armed(True)
    cycle(case, 140, 1000, mode='NON_EXPORT')
    assert [(line['order'], line['mode']) for line in lines(caplog)] == [
        ('NON_EXPORT', 'block_discharge'), ('None', 'released'), ('NON_EXPORT', 'block_discharge')]


def test_changes_near_the_limit_give_at_most_one_line_a_minute_and_end_with_the_last_state(case, caplog):
    case.app.set_armed(True)
    for index in range(8):  # EOS plans are read every 15 s: each cycle sees the changed order.
        cycle(case, index * 20, 1000, mode='FORCED_CHARGE' if index % 2 else 'IDLE')
    assert [line['order'] for line in lines(caplog)] == ['IDLE', 'FORCED_CHARGE', 'IDLE']
    cycle(case, 200, 1000, mode='FORCED_CHARGE')
    assert [line['order'] for line in lines(caplog)][3:] == ['FORCED_CHARGE']


def test_no_measured_or_commanded_power_reaches_the_log(case, caplog):
    case.app.set_armed(True)
    cycle(case, 0, 16013)
    record = next(record for record in caplog.records if record.getMessage().startswith('Storage control:'))
    assert not re.search(r'\d', record.getMessage())


def test_a_storage_that_is_not_controlled_is_not_logged(case, caplog):
    case.app.set_armed(False)
    cycle(case, 0, 1000)
    assert lines(caplog) == []


class TestFleetStorageLog(FleetCase):
    def test_the_shared_storage_is_logged_once_for_all_vehicles(self):
        app, ha, opts, _ = self.setup_fleet()
        app.set_armed(True)
        with self.assertLogs('custom_components.eos_energiezentrale', 'INFO') as logs:
            app.tick(NOW, 0)
        found = [line for line in logs.output if 'Storage control:' in line]
        self.assertEqual(len(found), 1, logs.output)
        self.assertIn('order=NON_EXPORT mode=block_discharge', found[0])

    def test_a_grid_charge_ended_during_a_held_storage_reading_is_logged(self):
        app, ha, opts, _ = self.setup_fleet()
        app.config.eos.plan.return_value = {'generated_at': NOW.isoformat(), 'instructions': [
            instruction(NOW, 'FORCED_CHARGE', 1.)] + [
            {**instruction(NOW, 'NON_EXPORT'), 'resource_id': row['resource']} for row in definitions()]}
        app.set_armed(True)
        with self.assertLogs('custom_components.eos_energiezentrale', 'INFO') as logs:
            for seconds in (0, 40, 65):
                now = NOW + timedelta(seconds=seconds)
                for row in ha.rows.values():
                    row['last_reported'] = row['last_updated'] = now.isoformat()
                if seconds == 65:  # The reading of second 40 is held; the house draws far too much.
                    app.battery_driver.read = Mock(side_effect=TimeoutError('timed out'))
                    ha.rows[opts['grid_entity']]['state'] = '60000'
                app.tick(now, seconds)
        found = [line for line in logs.output if 'Storage control:' in line]
        self.assertEqual(len(found), 2, logs.output)
        self.assertIn('order=FORCED_CHARGE mode=limits charge=blocked discharge=blocked cut=import_limit', found[1])
