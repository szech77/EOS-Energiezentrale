"""Report of the commands sent to devices, for the write monitor.

The monitor only observes: a failing report never reaches a command or the control cycle. A device
counts what it confirmed or may have received (a lost answer counts); a rejected command, a command
that was never sent and a command held back in shadow mode do not count.
"""
from dataclasses import dataclass
import logging

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class WriteDurability:
    """What the maker of a device says about writing its settings; no own assumptions.

    ``cycles`` is the documented number of changes of one setting in permanent memory (0: no figure),
    ``volatile`` names the settings the device keeps in RAM. ``indirect``: the plugin writes through a
    bridge that may serve other inverters too, so the figure is only the named maker's.
    """
    cycles: int = 0
    maker: str = ''
    source_url: str = ''
    indirect: bool = False
    volatile: frozenset = frozenset()


def report_write(listener, *values):
    """Call ``listener(*values)`` if one is set; a failing listener is logged, never raised."""
    if listener is None:
        return
    try:
        listener(*values)
    except Exception as error:  # Observation only: device code must go on unchanged.
        _LOGGER.warning('write_monitor record_failed: %s', type(error).__name__)


def entity_names(ids):
    """Entity id to setting name; the clearest name wins when one entity serves several keys.

    ``setting_<name>`` is clearest. ``mode`` and the switches that reuse a limit entity
    (``grid_charge``, ``grid_discharge``) are the weakest names.
    """
    weak = {'mode', 'grid_charge', 'grid_discharge'}
    ordered = sorted(ids.items(), key=lambda item: (item[0].startswith('setting_'), item[0] not in weak))
    return {entity: key.removeprefix('setting_') for key, entity in ordered if entity}
