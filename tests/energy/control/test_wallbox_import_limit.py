"""The wallbox near the grid import limit: cut at once, raise and restart only after a hold time."""
from dataclasses import replace
from datetime import timedelta
from random import Random

import pytest

from custom_components.eos_energiezentrale.energy.control.storage_power import StoragePower
from custom_components.eos_energiezentrale.energy.model.domain import (
    GRID_CHARGE_HOLD_S, THREE_PHASES_HOLD_S, VEHICLE_IMPORT_MARGIN_W, vehicle_within_import_limit,
)
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from helpers.common import NOW
from helpers.plant import Plant, WALLBOX, writes

MIN_THREE_PHASES_W = 6 * 3 * 230


@pytest.fixture
def plant(tmp_path):
    def build(options=None, **settings):
        built = Plant(tmp_path / 'site', **{'phase_wait_s': 60, **(options or {})})
        built.site.settings(**settings)
        # At its lowest state of charge the storage covers nothing.
        built.ha.rows[built.site.app.config.battery.ids['soc']]['state'] = '20'
        built.app.set_armed(True)
        return built
    return build


@pytest.mark.parametrize('free, current, limited_s, expected', [
    # Not restricted before: everything that is free.
    (9000, 0, None, 9000),
    # A cut and a stop never wait.
    (5000, 7000, 0, 5000),
    (0, 7000, 0, 0),
    # A rise and a restart wait for the hold time, then keep their distance to the limit.
    (9000, 5000, GRID_CHARGE_HOLD_S - 1, 5000),
    (9000, 0, GRID_CHARGE_HOLD_S - 1, 0),
    (9000, 5000, GRID_CHARGE_HOLD_S, 9000 - VEHICLE_IMPORT_MARGIN_W),
    (5100, 5000, GRID_CHARGE_HOLD_S, 5000),
])
def test_a_vehicle_is_cut_at_once_and_raised_after_the_hold_time(free, current, limited_s, expected):
    assert vehicle_within_import_limit(free, current, limited_s) == expected


@pytest.mark.parametrize('limit, wait, house', [(17250, 60, 13500), (11000, 600, 2000)])
def test_the_current_is_cut_at_once_while_pv_charging_waits_for_its_end(plant, limit, wait, house):
    site = plant({'grid_limit_w': limit, 'phase_wait_s': wait}, pv=True)
    assert site.run(400 + wait, 1000, pv=14000)[-1]['car'] == 11040
    rows = site.run(wait, house, pv=1000)
    assert rows[0]['grid'] > limit
    assert all(row['grid'] <= limit for row in rows[1:])
    # The stop itself still waits for a lasting lack of surplus.
    assert writes(rows, WALLBOX['enable']) == []
    assert writes(site.run(10, house, pv=1000), WALLBOX['enable']) == [False]


@pytest.mark.parametrize('every_s', [5, 20])
@pytest.mark.parametrize('seed', range(3))
def test_a_surplus_around_the_single_phase_minimum_does_not_restart_the_wait(plant, seed, every_s):
    site, random = plant(pv=True, battery_pv_support=False), Random(seed)
    site.run(460, 1000, pv=14000)
    rows = []
    for _ in range(80 // every_s):
        # 1380 W, the least one phase needs, varying by 500 W.
        rows += site.run(every_s, 3000 - 1380 + random.uniform(-500, 500), pv=3000)
    # At once the lowest current, after the wait the three phases end.
    assert writes(rows, WALLBOX['current'])[0] == 6
    assert rows[1]['car'] == MIN_THREE_PHASES_W
    assert writes(rows, WALLBOX['enable'])[0] is False


@pytest.mark.parametrize('phase_auto', [False, True])
@pytest.mark.parametrize('every_s, amplitude', [(5, 300), (5, 800), (20, 800), (60, 800)])
def test_a_varying_house_load_near_the_limit_switches_the_wallbox_only_a_few_times_per_hour(
        plant, phase_auto, every_s, amplitude):
    """4500 W stay free on average, three phases need 4140 W."""
    site, random = plant({'grid_limit_w': 11000}, fast=True, phase_auto=phase_auto), Random(1)
    rows = []
    for _ in range(3600 // every_s):
        rows += site.run(every_s, 11000 - 100 - 4500 + random.uniform(-amplitude, amplitude))
    starts = writes(rows, WALLBOX['enable']).count(True)
    assert 1 <= starts <= 16  # Without the hold time up to 130.
    assert len(writes(rows, WALLBOX['phases'])) <= 14  # Without the hold time up to 67.
    assert len(writes(rows, WALLBOX['current'])) <= 30


def test_charging_resumes_a_hold_time_after_the_limit_stopped_it(plant):
    site = plant({'grid_limit_w': 11000}, fast=True, phase_auto=False)
    site.run(60, 5000)
    assert writes(site.run(30, 8000), WALLBOX['enable']) == [False]
    stopped = next(row['seconds'] for row in site.log if (WALLBOX['enable'], False) in row['writes'])
    site.run(400, 5000)
    started = next(row['seconds'] for row in site.log
                   if row['seconds'] > stopped and (WALLBOX['enable'], True) in row['writes'])
    assert GRID_CHARGE_HOLD_S <= started - stopped <= GRID_CHARGE_HOLD_S + 20


def test_a_plan_the_limit_never_restricted_is_followed_without_a_hold_time(plant):
    site = plant({'grid_limit_w': 17250}, fast=True, phase_auto=False)
    site.run(30, 1000)
    site.site.settings(fast=False, phase_auto=False)
    assert site.run(30, 1000)[-1]['car'] == 0
    site.site.settings(fast=True, phase_auto=False)
    assert site.run(30, 1000)[-1]['car'] == 11040


@pytest.mark.parametrize('back_s', [300, 3600])
def test_a_clock_set_back_does_not_delay_the_wallbox(plant, back_s):
    site = plant(pv=True, battery_pv_support=False)
    site.run(400, 1000, pv=14000)
    # A command right before the clock goes back.
    site.run(60, 1000, pv=9000)
    site.clock_offset = -back_s
    rows = site.run(90, 1000, pv=500)
    assert writes(rows, WALLBOX['current'])[0] == 6
    assert writes(rows, WALLBOX['enable']) == [False]


def test_a_clock_set_back_does_not_block_grid_charging_of_the_storage():
    power = StoragePower()
    power.begin_cycle(NOW)
    power.sending(BatteryCommand('grid_charge', 2000), NOW, NOW, 0, 0)
    power.confirmed(BatteryCommand('grid_charge', 2000), NOW)
    back = NOW - timedelta(hours=1)
    # The vehicle controllers of a fleet begin the same cycle more than once.
    power.begin_cycle(back)
    power.begin_cycle(back)
    assert power.changed_seconds(back + timedelta(seconds=GRID_CHARGE_HOLD_S)) == GRID_CHARGE_HOLD_S


def switched(site, start=0):
    """When the wallbox was switched on and off, as (seconds, on)."""
    return [(row['seconds'], value) for row in site.log if row['seconds'] >= start
            for value in writes([row], WALLBOX['enable'])]


def planned_power(site, watts):
    """EOS plans ``watts`` for the vehicle."""
    regulate = site.app.regulate_car
    site.app.regulate_car = lambda box, live, planned, *rest: regulate(box, live, min(planned, watts), *rest)


def test_a_stop_while_the_limit_switches_to_one_phase_waits_as_well(plant):
    site = plant({'grid_limit_w': 17250}, fast=True, phase_auto=True)
    site.run(60, 1000)
    site.run(5, 14000)
    site.run(5, 17000)
    site.run(400, 1000)
    (stopped, _), (started, on), *_ = switched(site, 60)
    assert on and GRID_CHARGE_HOLD_S <= started - stopped <= GRID_CHARGE_HOLD_S + 30


@pytest.mark.parametrize('watts', [4400, 11040])
def test_a_load_that_ends_while_the_phases_switch_does_not_bring_back_three_phases_at_once(plant, watts):
    site = plant({'grid_limit_w': 11000 if watts == 4400 else 17250}, fast=True, phase_auto=True)
    planned_power(site, watts)
    site.run(60, 3000)
    site.run(5, 7500 if watts == 4400 else 14000)
    rows = site.run(THREE_PHASES_HOLD_S - 20, 3000)
    assert [int(value) for value in writes(rows, WALLBOX['phases'])] == [1]
    # One phase starts right after the switch and goes on; its current may rise after the usual hold time.
    assert writes(rows, WALLBOX['enable']) == [True]
    assert rows[-1]['car'] > 3500
    assert int(writes(site.run(120, 3000), WALLBOX['phases'])[-1]) == 3


@pytest.mark.parametrize('phase_auto', [False, True])
@pytest.mark.parametrize('house', [1900, 6500])
def test_a_start_that_is_reported_late_is_not_stopped_by_its_own_hold_time(plant, house, phase_auto):
    site = plant({'grid_limit_w': 11000}, fast=True, phase_auto=phase_auto)
    site.start_report_s = 30
    site.run(1800, house)
    assert [on for _, on in switched(site)].count(False) == 0
    assert all(row['car'] > 0 for row in site.log[-300:])
    assert max(row['grid'] for row in site.log) <= 11000


def test_a_start_that_is_never_reported_still_ends_the_hold_time(plant):
    """As in shadow mode: the repeated start command must not begin the hold time again."""
    site = plant({'grid_limit_w': 11000}, fast=True, phase_auto=False)
    site.start_report_s = 10**6
    site.run(60, 6000)
    before = site.log[-1]['car']
    rows = site.run(GRID_CHARGE_HOLD_S + 60, 2000)
    assert 0 < before < rows[-1]['car']


@pytest.mark.parametrize('share', [.6, 1])
def test_an_on_off_charger_keeps_the_hold_time_also_for_a_smaller_plan(plant, share):
    site = plant({'grid_limit_w': 17250}, fast=True, phase_auto=False)
    driver = site.app.config.wallbox
    driver.features = replace(driver.features, phase_switching=False, fixed_current=True)
    planned_power(site, share * 11040)
    for _ in range(60):
        site.run(30, 5000)
        site.run(30, 8000)
    assert 1 <= [on for _, on in switched(site)].count(True) <= 12  # Without the hold time 60.


@pytest.mark.parametrize('seed', range(3))
def test_a_plan_just_above_three_phases_does_not_change_the_phases_all_the_time(plant, seed):
    site, random = plant({'grid_limit_w': 11000}, fast=True, phase_auto=True), Random(seed)
    planned_power(site, 4300)
    for _ in range(720):
        site.run(5, 11000 - 100 - 4500 + random.uniform(-800, 800))
    # About 100 without any hold time, up to 28 if three phases came back with the usual one.
    assert 1 <= [on for _, on in switched(site)].count(True) <= 18


def test_pv_charging_does_not_wait_for_three_phases_after_a_cut_by_the_limit(plant):
    site = plant({'grid_limit_w': 11000}, fast=True, phase_auto=True)
    site.run(60, 1000)
    site.run(60, 8500)
    assert int(site.value(WALLBOX['phases'])) == 1
    site.site.settings(fast=False, pv=True, phase_auto=True, battery_pv_support=False)
    assert int(writes(site.run(400, 1000, pv=14000), WALLBOX['phases'])[-1]) == 3


@pytest.mark.parametrize('late', [30, 60])
def test_a_power_that_is_reported_late_does_not_stop_the_own_start(plant, late):
    site = plant({'grid_limit_w': 11000}, fast=True, phase_auto=False)
    site.start_report_s = site.power_report_s = late
    site.run(1800, 1900)
    assert [on for _, on in switched(site)].count(False) == 0
    assert all(row['car'] > 0 and row['grid'] <= 11000 for row in site.log[1:])


def test_a_power_that_is_reported_late_does_not_delay_a_cut_or_a_smaller_plan(plant):
    site = plant({'grid_limit_w': 11000}, fast=True, phase_auto=False)
    site.power_report_s = 60
    site.run(10, 1900)
    # Above the limit the charge is cut in the first cycle that sees it.
    assert site.run(10, 9000)[-1]['car'] == 0
    site = plant({'grid_limit_w': 17250}, fast=True, phase_auto=False)
    site.power_report_s = 60
    site.run(10, 1000)
    planned_power(site, 5000)
    assert 0 < site.run(30, 1000)[-1]['car'] <= 5000
