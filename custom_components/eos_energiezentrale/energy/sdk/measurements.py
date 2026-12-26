"""Measurement vocabulary of the plugin API and the check of declared plugin measurements."""
from collections.abc import Mapping
from datetime import datetime

from .contracts import Measurement, PluginContractError
from .sanitiser import bounded
from .states import measurement_max_age

# Unchanged vehicle values may legitimately keep their timestamp for a day;
# an older report is no basis for charging decisions or diagnostics.
CAR_SOC_MAX_AGE_S = 36 * 3600

SOURCES = {
    "solar": ("pv_entity", "solar", "W", 45),
    "grid": ("grid_entity", "power", "W", 45),
    "house_total": ("house_entity", "power", "W", 120),
    "heat": ("heat_entity", "power", "W", 120),
    "price": ("price_entity", "price", "ct/kWh", 3600),
    "car_soc": ("car_soc_entity", "soc", "%", CAR_SOC_MAX_AGE_S),
    "heat_load": ("heat_load_entity", "soc", "%", 120),
    # Vehicle range in km (mi sensors are converted); optional, display only.
    "car_range": ("car_range_entity", "range", "km", CAR_SOC_MAX_AGE_S),
    # CO2 intensity of grid electricity, e.g. Electricity Maps; optional, only for the avoided CO2.
    "co2_intensity": ("co2_entity", "co2", "g/kWh", 7200),
}
# House consumption is inverter AC plus the grid meter, read one after the other. A power
# change between both reads can make the sum slightly negative; that is no load.
HOUSE_SKEW_W = 200


def house_consumption(ac, grid):
    """House consumption in W from inverter AC and grid import, None if unknown or implausible."""
    if ac is None or grid is None:
        return None
    house = ac + grid
    return bounded(0 if -HOUSE_SKEW_W <= house < 0 else house, 0, 1000000)


MEASUREMENT_KEYS = frozenset(SOURCES) | {"battery_soc", "battery_charge", "battery_discharge", "car", "inverter_ac"}
SENSOR_OPTIONS = frozenset(item[0] for item in SOURCES.values())

# The sign of the grid sensor. The Energiezentrale works with import positive and export negative; a meter that
# counts export as positive is turned where its sensor is read (``measurements/sources.py``) and where the
# history of the sensor is read, so that control, display and accounting see the same values as before.
GRID_SIGN_OPTION = 'grid_power_sign'
GRID_SIGNS = ('import_positive', 'export_positive')


def grid_factor(options):
    """-1 for a grid sensor that counts export as positive, else 1."""
    return -1 if options.get(GRID_SIGN_OPTION) == 'export_positive' else 1


def checked_measurements(values, declared, now):
    if not isinstance(values, Mapping) or values.keys() - set(declared):
        raise PluginContractError("Undeclared plugin measurements")
    result = {}
    for key, item in values.items():
        if key not in MEASUREMENT_KEYS or not isinstance(item, Measurement):
            raise PluginContractError("Invalid plugin measurement")
        limit = 100 if key in {"car_soc", "battery_soc", "heat_load"} else 5000 if key == "car_range" else 1000000
        low = -1000 if key == "price" else -limit if key in {"grid", "inverter_ac"} else 0
        high = 1000 if key == "price" else limit
        value = bounded(item.value, low, high)
        stamp = item.sample
        age = SOURCES[key][3] if key in SOURCES else 120
        age = measurement_max_age(key, value, age)
        if (not isinstance(stamp, datetime) or stamp.utcoffset() is None
                or not 0 <= (now - stamp).total_seconds() < age):
            value = None
        result[key] = Measurement(value, stamp if value is not None else None)
    return result
