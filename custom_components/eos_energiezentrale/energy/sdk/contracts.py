"""Versioned hardware plugin API. Public methods enforce the safety boundary."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from datetime import datetime
from time import monotonic
from typing import ClassVar, Mapping

from .write_report import WriteDurability, report_write

API_VERSION = 2
# A state-of-charge entity that reports only on change keeps its last value this long
# (option battery_soc_hold_h); 0 disables it. A brief gap is bridged for DEVICE_READ_GRACE_S.
SOC_HOLD_S = 12 * 3600
SOC_HOLD_MAX_S = 172800
# A stop that fresh readings keep confirming is sent again only after this long, as a safeguard.
STOP_REPEAT_S = 900
# A stopped wallbox reporting more power than this is not idle.
STOPPED_IDLE_W = 30


@dataclass(frozen=True)
class BatteryCommand:
    mode: str
    charge_w: float = 0
    discharge_w: float = 0
    min_soc: float | None = None
    max_soc: float | None = None
    net_demand_w: float | None = None
    required_discharge_w: float = 0
    #: False while the feed-in price is negative: the plant must not feed into the grid (a plugin whose
    #: ``features.export_control`` is True stops PV export too). The core never sends False otherwise.
    export_allowed: bool = True


@dataclass(frozen=True)
class PluginInfo:
    identifier: str
    name: str
    kind: str
    api_version: int = API_VERSION


@dataclass(frozen=True)
class PluginField:
    key: str
    label: str
    kind: str = "entity"
    required: bool = True
    default: object = None
    domains: tuple[str, ...] = ()
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class BatteryFeatures:
    charge_limit: bool = True
    discharge_limit: bool = True
    grid_charge: bool = True
    grid_discharge: bool = False
    #: The plugin can stop all grid export (PV export included) on ``BatteryCommand.export_allowed=False``.
    export_control: bool = False


@dataclass(frozen=True)
class BatteryNameplate:
    """What a storage says about itself while it is set up; None where it does not say."""
    capacity_wh: int | None = None
    charge_w: int | None = None
    discharge_w: int | None = None
    #: PV and storage share this device (True) or the storage has an inverter of its own (False).
    hybrid: bool | None = None
    #: True when it measures the house connection right now.
    grid_meter: bool | None = None


@dataclass(frozen=True)
class WallboxFeatures:
    phase_switching: bool = True
    optional_connection: bool = False
    # Only on or off at the charger's own current (e.g. a switched socket); see controller.
    fixed_current: bool = False
    # False: the wallbox is only measured (e.g. the generic wallbox without control entities);
    # the vehicle is planned by EOS, but charging control cannot be enabled.
    control: bool = True


@dataclass(frozen=True)
class Measurement:
    """Canonical units: W, ct/kWh or percent; timestamp of the observation."""
    value: float | None
    sample: datetime | None


@dataclass(frozen=True)
class InverterReading:
    measurements: Mapping[str, Measurement] = field(default_factory=dict)


class InverterDriver(ABC):
    """Read-only generation device, with the same measurement safety boundary."""
    provides_site_consumption: ClassVar[bool] = False
    measurement_keys: ClassVar[tuple[str, ...]] = ("solar", "inverter_ac")
    info: ClassVar[PluginInfo]
    configuration: ClassVar[tuple[PluginField, ...]]
    ids: Mapping[str, str]

    def close(self) -> None:
        """Close connections of the plugin once control has ended; by default there are none."""

    def read(self, states: dict, now: datetime) -> InverterReading:
        from .measurements import checked_measurements
        from .diagnostics import checked_plugin_read
        def collect():
            value = self._read(states, now)
            if not isinstance(value, InverterReading):
                raise PluginContractError("Inverter plugin must return InverterReading")
            return replace(value, measurements=checked_measurements(value.measurements, self.measurement_keys, now)), value
        return checked_plugin_read(self, now, collect)

    def has_storage(self) -> bool:
        """Asked once while the device is set up: does it have a battery, so that it belongs to the storages?"""
        return False

    @abstractmethod
    def _read(self, states: dict, now: datetime) -> InverterReading: ...


@dataclass(frozen=True)
class PowerSupplyReading:
    """Explicit operating mode, independent of measured grid power."""
    mode: str
    sample: datetime | None


@dataclass(frozen=True)
class BatteryReading:
    soc: float | None
    charge: float | None
    discharge: float | None
    soc_sample: datetime | None = None
    charge_sample: datetime | None = None
    discharge_sample: datetime | None = None
    measurements: Mapping[str, Measurement] = field(default_factory=dict)
    power_supply: PowerSupplyReading | None = None
    #: 'measured', 'held' (last value kept, see BatteryDriver.read) or 'none'; set by the driver.
    soc_source: str | None = None


@dataclass(frozen=True)
class WallboxReading:
    watts: float | None
    status: str
    enabled: bool
    phases: int | None
    amps: float | None
    step: float | None
    maximum: float | None
    sample: datetime | None
    measurements: Mapping[str, Measurement] = field(default_factory=dict)
    max_phases: int | None = None
    nominal_voltage: float | None = None

    @property
    def max_power_w(self):
        return self.maximum * self.max_phases * self.nominal_voltage if all(
            value is not None for value in (self.maximum, self.max_phases, self.nominal_voltage)) else None

    @property
    def plugged(self):
        return self.status in {"connected", "charging", "wakeup"}

    @property
    def charging(self):
        return self.enabled and self.status == "charging" and (self.watts or 0) > 500


class PluginContractError(ValueError):
    """A plugin does not satisfy the published API."""


class UnsupportedFeature(PluginContractError):
    """A command requests a capability this device does not provide."""


class BatteryDriver(ABC):
    #: True only if every write of the plugin goes through ``self.ha`` (Home Assistant entities).
    #: Shadow mode (control area computes, writes nothing) needs it: a plugin with a transport of
    #: its own would still write, so shadow mode is refused for it.
    writes_via_home_assistant: ClassVar[bool] = False
    uses_dispatch_context: ClassVar[bool] = False
    # True only for a measured site total, not grid + this inverter's output.
    provides_site_consumption: ClassVar[bool] = False
    soc_max_age: ClassVar[int] = 120
    #: Seconds a SoC entity that reports only on change stays valid (0: off); set by control.
    soc_hold_s: float = SOC_HOLD_S
    measurement_keys: ClassVar[tuple[str, ...]] = ("battery_soc", "battery_charge", "battery_discharge")
    info: ClassVar[PluginInfo]
    configuration: ClassVar[tuple[PluginField, ...]]
    features: BatteryFeatures
    ids: Mapping[str, str]
    write_durability: ClassVar[WriteDurability] = WriteDurability()
    #: Set by the write monitor: called with (setting, value) for every command sent to the device.
    write_listener = None

    def written(self, setting: str, value) -> None:
        """A command reached, or may have reached, the device. Entity writes are reported by the
        adapter; a plugin with a transport of its own calls this after each write. Observation only."""
        report_write(self.write_listener, setting, value)

    def write_sources(self):
        """(name or None, driver) of every device this driver writes to; one for most plugins."""
        return ((None, self),)

    def nameplate(self) -> BatteryNameplate | None:
        """Asked once while the device is set up, to fill in its key data. Reads only."""
        return None

    def power_limits(self, states: dict) -> tuple[float, float] | None:
        """Optional current hardware caps (charge W, discharge W), without writes."""
        return None

    @property
    def grid_charge_available(self) -> bool:
        """False while the storage would refuse a grid charge (``GridChargeUnavailable``); known without a request."""
        return True

    def close(self) -> None:
        """Close connections of the plugin once control has ended; by default there are none."""

    def read(self, states: dict, now: datetime) -> BatteryReading:
        from .sanitiser import battery_reading
        from .measurements import checked_measurements
        from .diagnostics import checked_plugin_read
        from .issues import DEVICE_READ_GRACE_S
        def collect():
            self._soc_held, self._soc_held_sample = False, None
            raw = self._read(states,now)
            held = self._soc_held is True
            hold = None
            if held:
                if self._soc_held_sample is not None and isinstance(raw, BatteryReading):
                    raw = replace(raw, soc_sample=self._soc_held_sample)
                limit = self.soc_hold_s if isinstance(self.soc_hold_s,(int,float)) and not isinstance(self.soc_hold_s,bool) else 0
                hold = min(max(limit, self.soc_max_age + DEVICE_READ_GRACE_S), SOC_HOLD_MAX_S)
            result = battery_reading(raw,now,soc_max_age=self.soc_max_age,soc_hold_s=hold)
            result = replace(result, soc_source='none' if result.soc is None else 'held' if held else 'measured')
            return replace(result, measurements=checked_measurements(result.measurements, self.measurement_keys, now)), raw
        return checked_plugin_read(self, now, collect)

    def apply(self, command: BatteryCommand, states: dict) -> None:
        from .sanitiser import battery_command
        command = battery_command(command)
        if command.mode in {"grid_charge","grid_discharge"} and not getattr(self.features,command.mode):
            raise UnsupportedFeature(command.mode)
        if command.mode in {"limits","block_discharge"} and (not self.features.charge_limit or not self.features.discharge_limit):
            raise UnsupportedFeature("battery limits")
        if command.export_allowed is False and not getattr(self.features,"export_control",False):
            raise UnsupportedFeature("export control")
        if self._apply(command,states) is not None:
            raise PluginContractError("Battery apply must return None")

    def release(self, states: dict) -> None:
        if self._release(states) is not None:
            raise PluginContractError("Battery release must return None")

    @abstractmethod
    def _read(self, states: dict, now: datetime) -> BatteryReading: ...
    @abstractmethod
    def _apply(self, command: BatteryCommand, states: dict) -> None: ...
    @abstractmethod
    def _release(self, states: dict) -> None: ...


class WallboxDriver(ABC):
    #: True only if every write of the plugin goes through ``self.ha`` (Home Assistant entities).
    #: Shadow mode (control area computes, writes nothing) needs it: a plugin with a transport of
    #: its own would still write, so shadow mode is refused for it.
    writes_via_home_assistant: ClassVar[bool] = False
    #: True if a plugin with a transport of its own holds every write back in shadow mode:
    #: it passes each setting to ``self.ha.hold(key, value)`` and sends nothing while that
    #: returns True (``self.ha`` is None outside the controller).
    shadow_capable: ClassVar[bool] = False
    device_key: ClassVar[str | None] = None
    measurement_keys: ClassVar[tuple[str, ...]] = ("car",)
    info: ClassVar[PluginInfo]
    configuration: ClassVar[tuple[PluginField, ...]]
    features: WallboxFeatures
    ids: Mapping[str, str]
    write_durability: ClassVar[WriteDurability] = WriteDurability()
    #: Set by the write monitor: called with (setting, value) for every command sent to the charger.
    write_listener = None

    def written(self, setting: str, value) -> None:
        """A command reached, or may have reached, the charger. Entity writes are reported by the
        adapter; a plugin with a transport of its own calls this after each write. Observation only."""
        report_write(self.write_listener, setting, value)

    def write_sources(self):
        """(name or None, driver) of every device this driver writes to; one for most plugins."""
        return ((None, self),)

    def close(self) -> None:
        """Close connections of the plugin once control has ended; by default there are none."""

    def read(self, states: dict, now: datetime) -> WallboxReading:
        from .sanitiser import wallbox_reading
        from .measurements import checked_measurements
        from .diagnostics import checked_plugin_read
        def collect():
            raw = self._read(states,now)
            result = wallbox_reading(raw,now)
            return replace(result, measurements=checked_measurements(result.measurements, self.measurement_keys, now)), raw
        return checked_plugin_read(self, now, collect)

    #: (monotonic time, shadow mode) of a successful stop with no other command since.
    _stop_sent = None

    def pause(self, state: WallboxReading) -> None:
        """Stop charging. Always sends; regulation asks ``stop_due`` before repeating a stop."""
        from .sanitiser import wallbox_reading
        self._stop_sent = None
        if self._pause(wallbox_reading(state)) is not None:
            raise PluginContractError("Wallbox pause must return None")
        self._stop_sent = (monotonic(), self._shadowed())

    def stop_due(self, state: WallboxReading) -> bool:
        """Whether a wallbox that must not charge needs its stop now.

        False only while the last command of this driver was a successful stop less than
        ``STOP_REPEAT_S`` ago and this fresh reading shows the wallbox locked and idle. Any
        doubt (no current measurement, unknown state, power drawn, another command since,
        shadow mode switched) means the stop is due.
        """
        sent = self._stop_sent
        return not (sent is not None and monotonic() - sent[0] < STOP_REPEAT_S and sent[1] == self._shadowed()
                    and state.sample is not None and state.enabled is False
                    and state.status in ('connected', 'disconnected')
                    and state.watts is not None and state.watts <= STOPPED_IDLE_W
                    and self.stop_holds())

    def stop_holds(self) -> bool:
        """Whether the device still holds its stop, as of the last read. A plugin whose release
        can read as off without its stop being set in the device overrides this."""
        return True

    def _shadowed(self) -> bool:
        return getattr(getattr(self, 'ha', None), 'shadow', False) is True

    def phase(self, phases: int, state: WallboxReading) -> bool:
        from .sanitiser import wallbox_reading
        self._stop_sent = None
        if type(phases) is not int or phases not in (1,3):
            raise PluginContractError("Invalid phase count")
        if not self.features.phase_switching:
            raise UnsupportedFeature("phase_switching")
        result = self._phase(phases,wallbox_reading(state))
        if type(result) is not bool:
            raise PluginContractError("Phase switch must return bool")
        return result

    def charge(self, amps: float, state: WallboxReading) -> None:
        from .sanitiser import charging_current, wallbox_reading
        self._stop_sent = None
        state = wallbox_reading(state)
        amps = charging_current(amps,state)
        if self._charge(amps,state) is not None:
            raise PluginContractError("Wallbox charge must return None")

    #: Vehicle restarts sent by ``_hold`` so far. A plugin that restarts a vehicle raises it
    #: by one before the restart command and never lowers it. Control compares it before and
    #: after each ``hold``: a restarted vehicle may draw its full power again, so its power
    #: counts against the import limit like a new release, also if the restart failed.
    restarts: int = 0

    def hold(self, amps: float, state: WallboxReading) -> None:
        """An unchanged charging release continues; drivers may recover a stalled vehicle,
        counted in ``restarts``."""
        from .sanitiser import charging_current, wallbox_reading
        self._stop_sent = None
        state = wallbox_reading(state)
        amps = charging_current(amps,state)
        if self._hold(amps,state) is not None:
            raise PluginContractError("Wallbox hold must return None")

    def _hold(self, amps: float, state: WallboxReading) -> None:
        """Optional; the default sends nothing."""
        return None

    @abstractmethod
    def _read(self, states: dict, now: datetime) -> WallboxReading: ...
    @abstractmethod
    def _pause(self, state: WallboxReading) -> None: ...
    @abstractmethod
    def _phase(self, phases: int, state: WallboxReading) -> bool: ...
    @abstractmethod
    def _charge(self, amps: float, state: WallboxReading) -> None: ...
