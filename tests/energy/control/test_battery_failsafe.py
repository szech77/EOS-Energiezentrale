"""Battery failsafe and SoC hold: no flapping between plan and inverter automatic.

Real Fronius plugin over a fake Home Assistant, a mocked EOS and the real controller. A cycle is
one control tick; ``Day`` keeps the plan, the EOS behaviour and the SoC sensor under the test's control.
"""
from collections import Counter
from datetime import timedelta
import json
import logging
from unittest.mock import Mock

import pytest

from custom_components.eos_energiezentrale.energy.control import controller as controller_module
from custom_components.eos_energiezentrale.energy.control.devices import set_soc_hold
from custom_components.eos_energiezentrale.energy.control.failsafe import FAILSAFE_ORDER, failsafe_inputs, failsafe_state
from custom_components.eos_energiezentrale.energy.model.domain import Instruction
from custom_components.eos_energiezentrale.energy.plugins.fronius import Fronius
from custom_components.eos_energiezentrale.energy.views.status import view_state
from helpers.common import NOW, instruction, temporary_project_directory
from helpers.controller import FleetCase, LocalHA, definitions
from helpers.shadow import ShadowSite

SOC = Fronius.defaults['soc']
HOUR = 3600


@pytest.fixture
def directory():
    with temporary_project_directory() as path:
        yield path


class Day(ShadowSite):
    """The control cycle of a site whose SoC sensor and EOS the test drives."""

    def __init__(self, directory, schedule=(('SELF_CONSUMPTION', 0),), **options):
        super().__init__(directory, **options)
        self.schedule = schedule
        self.valid_until = None
        self.eos_down = False
        self.soc_value = 50
        self.soc_state = None       # 'unavailable' etc. replaces the value
        self.reported = NOW         # when the SoC sensor last reported
        self.log = []               # (seconds, failsafe, soc_source, soc, writes)
        self.app.config.eos.plan.side_effect = self.fetch
        self.app.set_control(battery=True)

    def fetch(self):
        if self.eos_down:
            raise OSError('EOS offline')
        return self.plan(self.now)

    def plan(self, now, **_):
        orders = [instruction(NOW + timedelta(seconds=seconds), mode) for mode, seconds in self.schedule]
        plan = {'generated_at': now.isoformat(), 'instructions': [
            *orders, {**instruction(NOW, 'IDLE'), 'resource_id': self.options['vehicle_resource']}]}
        if self.valid_until is not None:
            plan['valid_until'] = (NOW + timedelta(seconds=self.valid_until)).isoformat()
        return plan

    def report(self, value=None, state=None):
        """The SoC sensor reports now (only on change, as a sensor that stays silent otherwise)."""
        if value is not None:
            self.soc_value = value
        self.soc_state = state
        self.reported = self.now

    def cycle(self, seconds, *, report=False):
        self.now = NOW + timedelta(seconds=seconds)
        self.ha.refresh(self.now)
        if report:
            self.reported = self.now
        self.ha.rows[SOC].update(state=self.soc_state or str(self.soc_value), last_reported=self.reported.isoformat(),
                                 last_updated=self.reported.isoformat())
        self.app.tick(self.now, seconds)
        live = self.app.live
        self.log.append((seconds, live['battery_failsafe'], live['battery_soc_source'], live['battery_soc'], len(self.ha.writes)))

    def run(self, start, end, step, **kwargs):
        for seconds in range(start, end, step):
            self.cycle(seconds, **kwargs)

    # What the cycles showed.
    def states(self):
        return [row[1] for row in self.log]

    def transitions(self):
        states = self.states()
        return [(a, b) for a, b in zip(states, states[1:]) if a != b]

    def command_changes(self):
        """Cycles in which something was written to the inverter."""
        writes = [0] + [row[4] for row in self.log]
        return sum(1 for a, b in zip(writes, writes[1:]) if b > a)


def day_site(directory, **options):
    return Day(directory, schedule=(('SELF_CONSUMPTION', 0), ('GRID_SUPPORT_IMPORT', 2 * HOUR), ('NON_EXPORT', 4 * HOUR),
                                    ('SELF_CONSUMPTION', 10 * HOUR), ('IDLE', 18 * HOUR), ('SELF_CONSUMPTION', 21 * HOUR)),
               **options)


# Minutes at which the sensor reports and the value it reports: a long idle night between 330 and 810.
REPORTS = {0: 40, 4: 41, 12: 42, 28: 45, 60: 50, 64: 51, 132: 60, 200: 66, 332: 70, 812: 55, 816: 54, 900: 52,
           1100: 60, 1300: 75, 1400: 78}


def run_day(directory, *, silent, hold_s=None):
    site = day_site(directory)
    if hold_s is not None:
        set_soc_hold(site.app.config.battery, hold_s)
    for minute in range(0, 24 * 60, 4):
        if minute in REPORTS:
            site.soc_value = REPORTS[minute]
        site.cycle(minute * 60, report=not silent or minute in REPORTS)
    return site


@pytest.fixture(scope='module')
def days():
    """The same day with a sensor that reports every cycle and with one that reports only on change."""
    with temporary_project_directory() as path:
        yield {'fresh': run_day(path / 'fresh', silent=False), 'silent': run_day(path / 'silent', silent=True)}


def test_a_silent_soc_sensor_costs_no_extra_command_over_a_day(days):
    reference, silent = days['fresh'], days['silent']
    held = Counter(row[2] for row in silent.log)
    assert silent.states().count('off') >= .99 * len(silent.log)
    assert held['held'] > .8 * len(silent.log) and held['none'] == 0
    # The plan alone decides: every command change of the day is a plan change.
    assert silent.command_changes() == reference.command_changes() == 6
    assert len(silent.ha.writes) == len(reference.ha.writes)
    assert not silent.transitions()
    assert silent.app.live['battery_soc'] == 78
    print(f"\n24 h, silent sensor: failsafe off {silent.states().count('off')}/{len(silent.log)}, "
          f"soc held {held['held']}, command changes {silent.command_changes()}, writes {len(silent.ha.writes)} "
          f"(fresh sensor: {reference.command_changes()} / {len(reference.ha.writes)})")


def test_without_the_hold_and_the_failsafe_the_silent_sensor_flaps_as_it_did(directory, days, monkeypatch):
    """The old behaviour: an expired SoC ended the command and the inverter went back to automatic."""
    monkeypatch.setattr(controller_module, 'failsafe_inputs', lambda order, soc, minimum: (order, soc))
    site = run_day(directory / 'old', silent=True, hold_s=0)
    reference = days['fresh']
    assert site.command_changes() > 3 * reference.command_changes()
    print(f"\n24 h, old behaviour: command changes {site.command_changes()}, writes {len(site.ha.writes)}")


def test_an_unavailable_soc_is_held_for_30_seconds_then_soc_unknown_and_back_once(directory):
    site = Day(directory, schedule=(('SELF_CONSUMPTION', 0),))
    site.run(0, 110, 10, report=True)
    site.soc_state = 'unavailable'
    site.run(110, 140, 10)
    assert {row[1] for row in site.log[-3:]} == {'off'} and {row[2] for row in site.log[-3:]} == {'held'}
    site.run(140, 310, 10)
    tail = site.log[-17:]
    assert {row[1] for row in tail} == {'soc_unknown'} and {row[2] for row in tail} == {'none'}
    assert all(row[3] is None for row in tail)
    # Never discharge: the limit written for the unknown SoC is zero.
    assert float(site.ha.rows[Fronius.defaults['discharge_limit']]['state']) == 0
    site.soc_state = None
    site.run(310, 400, 10, report=True)
    assert site.transitions() == [('off', 'soc_unknown'), ('soc_unknown', 'off')]
    assert site.command_changes() == 3


def test_a_silent_soc_beyond_the_limit_is_held_until_then_and_then_unknown(directory):
    site = Day(directory, schedule=(('SELF_CONSUMPTION', 0),), battery_soc_hold_h=1)
    assert site.app.config.battery.soc_hold_s == HOUR
    site.cycle(0, report=True)
    for seconds in range(300, 2 * HOUR, 300):
        site.cycle(seconds)
        battery = site.app.config.battery
        problems = [item for status in battery.telemetry_status for item in status['source_problems']
                    if item['measurement'] == 'battery_soc']
        if seconds < HOUR:
            assert site.log[-1][1:3] == ('off', 'held') and not problems
        else:
            assert site.log[-1][1:3] == ('soc_unknown', 'none') and problems[0]['reason'] == 'stale'
    assert site.transitions() == [('off', 'soc_unknown')]


def test_eos_unreachable_keeps_the_plan_for_an_hour_then_applies_once_and_recovers_once(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.run(0, 60, 15, report=True)
    site.eos_down = True
    site.run(60, 4200, 30, report=True)
    states = dict(zip((row[0] for row in site.log), site.states()))
    # The last plan is from second 45 at the latest.
    assert states[3570] == 'off' and states[3660] == 'eos_unreachable' and states[4170] == 'eos_unreachable'
    site.eos_down = False
    site.run(4200, 4500, 15, report=True)
    assert site.transitions() == [('off', 'eos_unreachable'), ('eos_unreachable', 'off')]
    # Plan command, failsafe command, plan command: one change in and one back.
    assert site.command_changes() == 3


def test_an_outage_never_extends_a_plan_past_its_end(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.valid_until = 600
    site.run(0, 60, 15, report=True)
    site.eos_down = True
    site.run(60, 900, 15, report=True)
    states = dict(zip((row[0] for row in site.log), site.states()))
    assert states[585] == 'off' and states[600] == 'eos_unreachable'


@pytest.mark.parametrize(('valid_until', 'remaining_s'), ((None, 3000), (1200, 555)))
def test_the_panel_names_the_cached_plan_as_long_as_the_storage_follows_it(directory, valid_until, remaining_s):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.valid_until = valid_until
    site.run(0, 60, 15, report=True)
    site.eos_down = True
    # Second 645: far beyond the five minutes of a vehicle. The last plan is from second 45.
    site.run(60, 660, 15, report=True)
    view = view_state(site.app.snapshot(site.now), site.now)
    assert view['eos_cache'] == {site.options['battery_resource']: {'remaining_s': remaining_s}}
    assert view['control_status'] == 'cached_eos'
    assert 'notice.eos_cached' in {item['message'] for item in view['notices']}
    # Once the plan is over, nothing is cached any more.
    site.run(660, 3750, 30, report=True)
    assert site.app.snapshot(site.now)['eos_cache'] == {}


def test_plans_without_the_storage_keep_the_last_one_for_five_minutes_only(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.run(0, 60, 15, report=True)
    # From second 60 on EOS answers, but its new plans hold no instruction for the storage.
    site.schedule = ()
    site.run(60, 900, 15, report=True)
    states = dict(zip((row[0] for row in site.log), site.states()))
    assert states[345] == 'off' and states[360] == 'plan_expired' and states[885] == 'plan_expired'
    view = view_state(site.app.snapshot(site.now), site.now)
    assert view['eos_cache'] == {}
    assert {'notice.eos_plan_incomplete', 'notice.battery_failsafe_plan_expired'} <= {
        item['message'] for item in view['notices']}


def test_an_answer_without_the_storage_ends_the_plan_held_through_an_outage(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.run(0, 60, 15, report=True)
    site.eos_down = True
    site.run(60, 1260, 30, report=True)
    assert set(site.states()) == {'off'}
    # EOS answers again after 20 minutes, but its plan holds nothing for the storage.
    site.eos_down = False
    site.schedule = ()
    site.cycle(1260, report=True)
    assert site.states()[-1] == 'plan_expired'


def test_an_outage_does_not_bring_back_a_plan_eos_has_replaced(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.run(0, 60, 15, report=True)
    # EOS answers without the storage until the failsafe has started; then it fails briefly three times.
    site.schedule = ()
    site.run(60, 900, 15, report=True)
    assert site.states()[-1] == 'plan_expired' and site.command_changes() == 2
    for start in (900, 1200, 1500):
        site.eos_down = True
        site.run(start, start + 30, 15, report=True)
        assert site.states()[-1] == 'eos_unreachable'
        assert site.options['battery_resource'] not in site.app.snapshot(site.now)['eos_cache']
        site.eos_down = False
        site.run(start + 30, start + 300, 15, report=True)
        assert site.states()[-1] == 'plan_expired'
    assert site.command_changes() == 2
    # A plan with the storage counts again, also through the next outage.
    site.schedule = (('NON_EXPORT', 0),)
    site.cycle(1800, report=True)
    site.eos_down = True
    site.log.clear()
    site.run(1815, 3000, 15, report=True)
    assert set(site.states()) == {'off'}


def test_an_outage_does_not_prolong_the_five_minutes_of_a_replaced_plan(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.run(0, 60, 15, report=True)
    site.schedule = ()
    site.run(60, 120, 15, report=True)
    site.eos_down = True
    site.run(120, 900, 15, report=True)
    states = dict(zip((row[0] for row in site.log), site.states()))
    assert states[345] == 'off' and states[360] == 'eos_unreachable' and states[885] == 'eos_unreachable'


def test_instructions_of_the_last_plan_still_change_during_an_outage(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0), ('SELF_CONSUMPTION', 1200)))
    site.run(0, 60, 15, report=True)
    site.eos_down = True
    site.run(60, 1200, 30, report=True)
    assert site.command_changes() == 1
    site.run(1200, 1500, 30, report=True)
    assert site.command_changes() == 2 and set(site.states()) == {'off'}


def test_an_expired_plan_with_eos_reachable_is_plan_expired_once(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.valid_until = 600
    site.run(0, 1800, 15, report=True)
    assert site.transitions() == [('off', 'plan_expired')]
    assert site.log[-1][1] == 'plan_expired'
    site.valid_until = None
    site.run(1800, 2400, 15, report=True)
    assert site.transitions() == [('off', 'plan_expired'), ('plan_expired', 'off')]
    assert site.command_changes() == 3


def test_failsafe_commands_are_self_consumption_without_grid_charge(directory):
    site = Day(directory, schedule=(('GRID_SUPPORT_IMPORT', 0),))
    site.valid_until = 600
    site.run(0, 1200, 20, report=True)
    assert site.log[-1][1] == 'plan_expired'
    # Self-consumption with the configured powers: limits, no grid charge, no export.
    assert site.app.battery_control_mode == 'limits'
    assert float(site.ha.rows[Fronius.defaults['discharge_limit']]['state']) > 0


def test_an_unknown_soc_never_discharges_but_a_planned_grid_charge_still_follows(directory):
    ids = Fronius.defaults
    site = Day(directory / 'grid', schedule=(('GRID_SUPPORT_IMPORT', 0),))
    site.run(0, 60, 10, report=True)
    site.soc_state = 'unavailable'
    site.run(60, 400, 10)
    assert site.log[-1][1] == 'soc_unknown'
    assert float(site.ha.rows[ids['grid_charge']]['state']) > 0
    assert float(site.ha.rows[ids['discharge_limit']]['state']) == 0
    site = Day(directory / 'self', schedule=(('SELF_CONSUMPTION', 0),))
    site.run(0, 60, 10, report=True)
    site.soc_state = 'unavailable'
    site.run(60, 400, 10)
    assert site.log[-1][1] == 'soc_unknown'
    assert float(site.ha.rows[ids['discharge_limit']]['state']) == 0 and float(site.ha.rows[ids['pv_limit']]['state']) > 0


def test_live_keeps_the_real_soc_and_exposes_the_failsafe_and_its_notice(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.run(0, 60, 10, report=True)
    site.soc_state = 'unavailable'
    site.run(60, 200, 10)
    live = site.app.live
    assert live['battery_soc'] is None and live['battery_soc_source'] == 'none' and live['battery_failsafe'] == 'soc_unknown'
    view = view_state(site.app.snapshot(site.now), site.now)
    notice = next(item for item in view['notices'] if item['code'] == 'battery_failsafe')
    assert notice['message'] == 'notice.battery_failsafe_soc_unknown' and notice['severity'] == 'warning'
    assert notice['scope'] == 'system' and notice['details']['reason'] == 'soc_unknown'
    site.soc_state = None
    site.run(200, 260, 10, report=True)
    view = view_state(site.app.snapshot(site.now), site.now)
    assert not [item for item in view['notices'] if item['code'] == 'battery_failsafe']


def test_the_failsafe_is_logged_once_per_change(directory, caplog):
    caplog.set_level(logging.INFO, logger='custom_components.eos_energiezentrale')
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.valid_until = 300
    site.run(0, 900, 15, report=True)
    records = [r for r in caplog.records if 'Battery failsafe' in r.getMessage()]
    assert [(r.levelno, r.getMessage()) for r in records] == [(logging.WARNING, 'Battery failsafe: state=plan_expired')]
    site.valid_until = None
    site.run(900, 1200, 15, report=True)
    records = [r for r in caplog.records if 'Battery failsafe' in r.getMessage()]
    assert records[-1].levelno == logging.INFO and records[-1].getMessage() == 'Battery failsafe: state=off'
    assert len(records) == 2


def test_switching_the_battery_area_off_releases_and_clears_the_failsafe(directory):
    site = Day(directory, schedule=(('NON_EXPORT', 0),))
    site.valid_until = 300
    site.run(0, 600, 15, report=True)
    assert site.app.battery_failsafe == 'plan_expired'
    site.app.set_control(battery=False)
    site.cycle(615, report=True)
    assert site.app.battery_failsafe == 'off' and site.app.live['battery_failsafe'] == 'off'
    assert 'battery_failsafe' not in site.app.visible_errors(site.now)


def test_the_failsafe_helpers():
    assert failsafe_state(None, 50, True) == 'eos_unreachable'
    assert failsafe_state(None, None, False) == 'plan_expired'
    order = Instruction(NOW, 'NON_EXPORT', 1.0)
    assert failsafe_state(order, None, False) == 'soc_unknown' and failsafe_state(order, 50, True) == 'off'
    assert failsafe_inputs(None, None, 20) == (FAILSAFE_ORDER, 20)
    assert failsafe_inputs(order, 55, 20) == (order, 55)
    assert FAILSAFE_ORDER.mode == 'SELF_CONSUMPTION' and FAILSAFE_ORDER.when.utcoffset() is not None


class FleetFailsafe(FleetCase):
    def test_the_failsafe_applies_on_the_fleet_battery_path(self):
        app, ha, _, _ = self.setup_fleet()
        plan = {'generated_at': NOW.isoformat(), 'valid_until': (NOW + timedelta(seconds=60)).isoformat(),
                'instructions': [instruction(NOW, 'NON_EXPORT')]}
        app.config.eos.plan.return_value = plan
        app.set_armed(True)
        for seconds in (0, 20, 40):
            app.tick(NOW + timedelta(seconds=seconds), seconds)
        self.assertEqual(app.live['battery_failsafe'], 'off')
        self.assertEqual(app.battery_driver.apply.call_args.args[0].mode, 'block_discharge')
        app.battery_driver.apply.reset_mock()
        # The plan has ended: control keeps the storage in self-consumption instead of releasing it.
        for seconds in (100, 120):
            app.tick(NOW + timedelta(seconds=seconds), seconds)
        command = app.battery_driver.apply.call_args.args[0]
        self.assertEqual((command.mode, command.charge_w), ('limits', 4760))
        app.battery_driver.release.assert_not_called()
        self.assertEqual(app.live['battery_failsafe'], 'plan_expired')
        self.assertIn('battery_soc_source', app.live)
        self.assertIn('battery_failsafe', app.visible_errors(NOW + timedelta(seconds=120)))

    def test_every_vehicle_sees_the_storage_plan_the_fleet_follows_while_eos_is_silent(self):
        app, _, _, _ = self.setup_fleet()
        app.set_armed(True)
        app.tick(NOW, 0)
        app.config.eos.plan.side_effect = OSError('EOS offline')
        # Beyond the five minutes after which only the storage keeps its plan.
        for seconds in range(20, 420, 20):
            app.tick(NOW + timedelta(seconds=seconds), seconds)
        self.assertEqual(app.live['battery_mode'], 'NON_EXPORT')
        self.assertEqual({child.live['battery_mode'] for _, child, _ in app.controllers}, {'NON_EXPORT'})

    def test_no_vehicle_follows_a_storage_plan_eos_has_replaced_before_the_outage(self):
        app, _, _, _ = self.setup_fleet()
        app.set_armed(True)
        app.tick(NOW, 0)
        plan, storage = app.config.eos.plan.return_value, app.config.options['battery_resource']
        rows = [row for row in plan['instructions'] if row['resource_id'] != storage]
        self.assertNotEqual(rows, plan['instructions'])
        for seconds in range(20, 420, 20):
            now = NOW + timedelta(seconds=seconds)
            app.config.eos.plan.return_value = {**plan, 'generated_at': now.isoformat(), 'instructions': rows}
            app.tick(now, seconds)
        app.config.eos.plan.side_effect = OSError('EOS offline')
        app.tick(NOW + timedelta(seconds=440), 440)
        self.assertEqual(app.live['battery_failsafe'], 'eos_unreachable')
        self.assertEqual({app.live['battery_mode'], *(child.live['battery_mode'] for _, child, _ in app.controllers)}, {None})


@pytest.mark.parametrize('hours,valid', [(0, True), (12, True), (48, True), (.5, True), (-1, False), (49, False), ('long', False)])
def test_the_hold_option_is_bounded_between_zero_and_48_hours(hours, valid):
    from custom_components.eos_energiezentrale.const import DEFAULTS, GROUPS, EXPERT_GROUPS
    from custom_components.eos_energiezentrale.flow.validation import validate_options
    from helpers.controller import OPTIONS
    options = {**DEFAULTS, **OPTIONS, 'wallbox_type': 'none', 'car_soc_entity': '', 'battery_soc_hold_h': hours}
    if valid:
        validate_options(options)
    else:
        with pytest.raises(ValueError):
            validate_options(options)
    assert DEFAULTS['battery_soc_hold_h'] == 12 and 'battery_soc_hold_h' in GROUPS['regulation']
    assert 'regulation' in EXPERT_GROUPS


def test_an_entry_without_the_option_gets_the_default_and_the_option_reaches_the_drivers(directory):
    from unittest.mock import Mock
    from custom_components.eos_energiezentrale.const import DEFAULTS
    from custom_components.eos_energiezentrale.energy.control.settings import Configuration
    from helpers.controller import OPTIONS
    options = {**DEFAULTS, **OPTIONS, 'wallbox_type': 'none', 'car_soc_entity': ''}
    options.pop('battery_soc_hold_h')
    assert Configuration(options, Mock(), directory / 'a').battery.soc_hold_s == 12 * HOUR
    assert Configuration({**options, 'battery_soc_hold_h': 0}, Mock(), directory / 'b').battery.soc_hold_s == 0
    assert Configuration({**options, 'battery_soc_hold_h': 2.5}, Mock(), directory / 'c').battery.soc_hold_s == 9000
