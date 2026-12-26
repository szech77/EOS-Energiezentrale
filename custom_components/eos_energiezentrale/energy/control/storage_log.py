"""Log lines of the storage control: what is commanded and why planned grid charging is cut.

The storage decides itself how it follows a command. Without these lines a log cannot tell a
command of this control from a change by another tool. No powers, SoC or other measurements.
"""
import logging

_LOGGER = logging.getLogger(__name__)

# Near a limit the command may change with every reading: at most one line in this time.
LOG_INTERVAL_S = 60
GRID_CHARGE_ORDERS = frozenset({'FORCED_CHARGE', 'GRID_SUPPORT_IMPORT'})


def import_cut(planned, limited, unheld, measured):
    """Why the import limit leaves less than the ``planned`` grid charge, 'none' if it does not.

    ``unheld`` is the command without the hold time after the last change.
    """
    if planned is None or planned.mode != 'grid_charge' or limited == planned:
        return 'none'
    if not measured:
        return 'measurement_missing'
    return 'import_limit_hold' if unheld.charge_w > limited.charge_w else 'import_limit'


def charge_cut(order, soc, max_soc, planned, cut, ordered=None, pv_support=False):
    """Why a grid charge ordered by EOS is not carried out in full; ``cut`` comes from import_cut.

    ``planned`` is the command with the peak shaving threshold of EOS applied, ``ordered`` the
    one of the mode alone, and ``pv_support`` that the battery support of a car replaces it.
    """
    if order is None or order.mode not in GRID_CHARGE_ORDERS:
        return 'none'
    if soc is not None and soc >= max_soc:
        return 'max_soc'
    if ordered is not None and ordered.mode != 'grid_charge':
        return 'eos_grid_power'
    if pv_support:
        return 'pv_support'
    if cut == 'none' and planned is not None and planned != ordered:
        return 'eos_threshold'
    return cut


class StorageLog:
    """Logs the storage control once per change, at most every ``LOG_INTERVAL_S`` seconds."""

    def __init__(self):
        self.logged = self.logged_at = None

    def reset(self):
        """The storage is not controlled any more: the next command is logged again."""
        self.logged = self.logged_at = None

    def released(self):
        """The storage was handed back: say so once, the last line no longer holds."""
        if self.logged is not None:
            _LOGGER.info('Storage control: order=None mode=released charge=own discharge=own cut=none '
                         'appliance_reserve=False shadow=%s', self.logged[-1])
        self.reset()

    def note(self, order, command, cut, *, appliance_reserve, shadow, clock):
        """``command`` is the one in effect, None for a storage left to itself."""
        def permitted(watts):
            return 'own' if command is None else 'allowed' if watts(command) > 0 else 'blocked'
        entry = (order.mode if order is not None else None, command.mode if command is not None else 'released',
                 permitted(lambda item: item.charge_w), permitted(lambda item: item.discharge_w), cut,
                 bool(appliance_reserve and cut.startswith('import_limit')), shadow)
        if entry == self.logged or self.logged_at is not None and 0 <= clock - self.logged_at < LOG_INTERVAL_S:
            return
        self.logged, self.logged_at = entry, clock
        _LOGGER.info('Storage control: order=%s mode=%s charge=%s discharge=%s cut=%s '
                     'appliance_reserve=%s shadow=%s', *entry)
