"""The threshold of a reserve does not raise a planned share of the discharge power."""
from custom_components.eos_energiezentrale.energy.model.domain import Instruction, battery_command
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from helpers.common import NOW

SETTINGS = {'battery_min_soc': 10, 'battery_max_soc': 90, 'battery_charge_w': 10000, 'battery_discharge_w': 10000,
            'eos_charge_w': 10000, 'eos_discharge_w': 10000, 'eos_grid_charge_w': 10000,
            'grid_limit_w': 17250, 'allow_battery_export': True}


def discharge(share, house, threshold, mode='SELF_CONSUMPTION', soc=60):
    order = Instruction(NOW, mode, 1, discharge_ceiling=share, native=True, peak_shaving_w=threshold)
    return battery_command(order, soc, SETTINGS, False, house, 0, 0).discharge_w


def test_the_planned_share_stays_the_upper_bound_above_a_reserve_threshold():
    assert discharge(.2, 6000, 1000) == 2000


def test_import_above_the_grid_limit_is_still_covered():
    # 17.25 kW connection: 20 kW house load needs 2.75 kW, more than the planned 2 kW.
    assert discharge(.2, 20000, 1000) == 2750


def test_a_threshold_of_eos_above_the_grid_limit_leaves_no_import_above_the_limit_uncovered():
    # EOS may plan with a higher limit than the connection has: the share is raised for 20 kW
    # house load above the threshold as well as for 19 kW below it.
    assert discharge(.2, 20000, 18000) == 2750
    assert discharge(.1, 19000, 20000) == 1750


def test_an_unrestricted_discharge_and_a_held_storage_are_unchanged():
    assert discharge(1, 6000, 1000) == 10000
    assert discharge(1, 6000, 1000, mode='NON_EXPORT') == 5000


def test_the_lowest_charge_level_is_kept():
    assert discharge(.2, 20000, 1000, soc=10) == 0
