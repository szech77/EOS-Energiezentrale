"""A planned export that is not allowed still lets the storage cover the house."""
import pytest

from custom_components.eos_energiezentrale.energy.model.domain import Instruction, battery_command
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from helpers.common import NOW

SETTINGS = {'battery_min_soc': 10, 'battery_max_soc': 90, 'battery_charge_w': 10000, 'battery_discharge_w': 10000,
            'eos_charge_w': 10000, 'eos_discharge_w': 10000, 'eos_grid_charge_w': 10000,
            'grid_limit_w': 17250, 'allow_battery_export': True}


@pytest.mark.parametrize('mode', ['GRID_SUPPORT_EXPORT', 'FORCED_DISCHARGE'])
@pytest.mark.parametrize('native', [True, False])
def test_the_house_is_covered_but_nothing_is_forced_into_the_grid(mode, native):
    order = Instruction(NOW, mode, .25, native=native)
    command = battery_command(order, 60, {**SETTINGS, 'allow_battery_export': False}, False, 4000, 0, 0)
    # Self-consumption without storing PV: the inverter follows the house load, never more.
    assert command == BatteryCommand('limits', 0, 10000)


def test_an_empty_storage_stays_off():
    order = Instruction(NOW, 'GRID_SUPPORT_EXPORT', 1, native=True)
    command = battery_command(order, 10, {**SETTINGS, 'allow_battery_export': False}, False, 4000, 0, 0)
    assert command == BatteryCommand('limits')
