"""Write monitor: counts the commands sent to devices. It only listens and never changes them.

Many devices store every written setting in permanent memory, so the number of writes matters.
Drivers report each command (see ``sdk/write_report.py``); the monitor sums them per hour in memory
and ``flush`` stores the sums in its own SQLite file. A locked file is tried again later, a damaged
one stops only the monitor. A storage setting commanded very often on one day is logged.
"""
from collections import deque
from datetime import datetime, timezone
import json
import logging
import math
import sqlite3
from threading import Lock

from ..adapters.write_log import RECENT, WriteLog
from ..sdk.contracts import BatteryDriver, WallboxDriver
from .devices import DeviceSite

_LOGGER = logging.getLogger(__name__)
# Hourly sums held while the file is locked; more are dropped, so memory stays bounded.
BUFFER = 5000
MAX_TEXT = 64
#: A storage setting commanded more often than this on one day is logged once: twice what a plan that
#: changes every hour costs, so only flapping or never confirmed values get there.
DAILY_WARNING = 48


def stored_value(value):
    """A command value as JSON text: whole floats as integers, long texts cut."""
    if isinstance(value, float):
        if not math.isfinite(value):
            value = str(value)
        elif value.is_integer():
            value = int(value)
    if not isinstance(value, (bool, int, float, str)):
        value = str(value)
    if isinstance(value, str):
        value = value[:MAX_TEXT]
    return json.dumps(value, ensure_ascii=False)


class WriteMonitor:
    def __init__(self, path, clock=lambda: datetime.now(timezone.utc), zone=timezone.utc):
        self.log = WriteLog(path)
        self.clock = clock
        #: Where a day begins for the warning.
        self.zone = zone
        #: 'ok', 'locked' (tried again) or 'unreadable' (stopped until the integration is loaded again).
        self.status = 'ok'
        #: {key: {'kind', 'name', 'plugin', 'durability'}} of the devices watched now.
        self.devices = {}
        self._lock = Lock()
        self._file_lock = Lock()
        self._hours = {}
        self._recent = deque(maxlen=RECENT)
        # {key: first watched hour} not stored yet, and the last value written per (device, setting).
        self._watched = {}
        self._last = {}
        # (day, commands) per (device, setting) of the storage devices; only in memory.
        self._today = {}

    def watch(self, key, kind, name=None, plugin=None, durability=None):
        """Register a device; returns the listener for its commands."""
        with self._lock:
            if key not in self.devices:
                self._watched.setdefault(key, self._hour(self.clock()))
            self.devices[key] = {'kind': kind, 'name': name, 'plugin': plugin, 'durability': durability}
        return lambda setting, value: self.record(key, setting, value)

    @staticmethod
    def _hour(moment):
        return int(moment.timestamp() // 3600)

    def record(self, device, setting, value):
        """Count one command; no file access, safe from every thread."""
        now = self.clock()
        self._warn_if_often(device, setting, now)  # Also without a usable file.
        text = stored_value(value)
        with self._lock:
            if self.status == 'unreadable':
                return
            # Unknown after a restart, so the first command of a setting counts as changed.
            changed = self._last.get((device, setting)) != text
            self._last[(device, setting)] = text
            key = (self._hour(now), device, setting)
            if key in self._hours or len(self._hours) < BUFFER:
                count, changes = self._hours.get(key, (0, 0))
                self._hours[key] = (count + 1, changes + changed)
            self._recent.append((now.isoformat(timespec='seconds'), device, setting, text))

    def _warn_if_often(self, device, setting, now):
        """Log the first command too many of a storage setting on one day."""
        entry = self.devices.get(device)
        if entry is None or entry['kind'] != 'battery':
            return
        durability = entry['durability']
        if durability is not None and setting in durability.volatile:
            return  # Kept in working memory, nothing wears out.
        day = now.astimezone(self.zone).date()
        with self._lock:
            seen, count = self._today.get((device, setting), (day, 0))
            count = count + 1 if seen == day else 1
            self._today[(device, setting)] = (day, count)
        if count == DAILY_WARNING + 1:
            _LOGGER.warning('write_monitor frequent_writes: plugin=%s setting=%s more than %d commands today; many '
                            'devices keep written settings in flash memory, which wears out: check what changes it',
                            entry['plugin'], setting, DAILY_WARNING)

    def flush(self):
        """Store what was counted since the last call (file access)."""
        with self._file_lock:
            with self._lock:
                if self.status == 'unreadable' or not (self._hours or self._watched):
                    return
                hours, self._hours = self._hours, {}
                recent, self._recent = list(self._recent), deque(maxlen=RECENT)
                watched, self._watched = self._watched, {}
            try:
                self.log.save(hours, recent, watched, self.clock().timestamp())
            except sqlite3.OperationalError as error:
                self._restore(hours, recent, watched)
                self._state('locked', error)
            except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as error:
                self._state('unreadable', error)
            else:
                self._state('ok')

    def _restore(self, hours, recent, watched):
        with self._lock:
            for key, (count, changed) in hours.items():
                if key in self._hours or len(self._hours) < BUFFER:
                    other = self._hours.get(key, (0, 0))
                    self._hours[key] = (count + other[0], changed + other[1])
            self._recent = deque(recent + list(self._recent), maxlen=RECENT)
            self._watched = {**self._watched, **watched}

    def _state(self, status, error=None):
        with self._lock:
            previous, self.status = self.status, status
            if status == 'unreadable':
                self._hours, self._recent, self._watched = {}, deque(maxlen=RECENT), {}
        if status != previous:
            if error is None:
                _LOGGER.info('write_monitor storage_restored')
            else:
                _LOGGER.warning('write_monitor storage_%s: %s', status, type(error).__name__)

    def read(self, select=None, recent_days=30):
        """Everything a report of one device needs (file access).

        ``select(keys, totals)`` picks the device; by default the one with most commands in the last
        ``recent_days``. Returns {'status', 'devices', 'since', 'device', 'hours', 'recent'}:
        ``hours`` {(hour, setting): (count, changed)}, ``recent`` [(time, device, setting, value)].
        """
        self.flush()
        start = self._hour(self.clock()) - recent_days * 24
        with self._file_lock:
            stored_since, totals, latest = {}, {}, []
            if self.status != 'unreadable':
                try:
                    stored_since, totals, latest = self.log.devices(), self.log.totals(start), self.log.latest()
                except sqlite3.OperationalError as error:
                    self._state('locked', error)
                except (sqlite3.Error, OSError, ValueError, TypeError) as error:
                    self._state('unreadable', error)
            with self._lock:
                since = {**self._watched, **stored_since}
                for (hour, device, _), (count, _changed) in self._hours.items():
                    if hour >= start:
                        totals[device] = totals.get(device, 0) + count
                latest = (latest + list(self._recent))[-RECENT:]
                keys = sorted(set(self.devices) | set(since))
            device = (select or (lambda keys, totals: None))(keys, totals)
            if device not in keys:
                device = max(keys, key=lambda key: (totals.get(key, 0), key in self.devices), default=None)
            hours = {}
            if device is not None and self.status != 'unreadable':
                try:
                    hours = self.log.hours(device)
                except sqlite3.OperationalError as error:
                    self._state('locked', error)
                except (sqlite3.Error, OSError, ValueError, TypeError) as error:
                    self._state('unreadable', error)
            with self._lock:
                for (hour, key, setting), (count, changed) in self._hours.items():
                    if key == device:
                        other = hours.get((hour, setting), (0, 0))
                        hours[(hour, setting)] = (other[0] + count, other[1] + changed)
                return {'status': self.status, 'devices': {key: self.devices.get(key) for key in keys},
                        'since': since, 'device': device, 'hours': hours, 'recent': latest}


def _sources(driver):
    """(key suffix, label suffix, driver) of every device the storage driver writes to."""
    if isinstance(driver, DeviceSite):
        for row, member in driver.batteries:
            for name, source in member.write_sources():
                yield (f"{row['id']}:{name}" if name else row['id'],
                       f"{row['name']} – {name}" if name else row['name'], source)
        return
    for name, source in driver.write_sources():
        yield (f'primary:{name}' if name else 'primary'), name, source


def watch_controller(monitor, app):
    """Listen to every storage and wallbox driver of ``app``; only the listener is set."""
    fleet = getattr(app, 'controllers', None)
    vehicles = [(identity, child) for identity, child, _ in fleet] if isinstance(fleet, list) else [(None, app)]
    storage = getattr(app, 'battery_driver', None) or app.config.battery
    if isinstance(storage, BatteryDriver) and storage.info.identifier != 'none':
        for suffix, name, driver in _sources(storage):
            driver.write_listener = monitor.watch(f'battery:{suffix}', 'battery', name, driver.info.identifier,
                                                  driver.write_durability)
    for identity, child in vehicles:
        wallbox = child.config.wallbox
        if isinstance(wallbox, WallboxDriver) and wallbox.info.identifier != 'none':
            driver_key = f'wallbox:{identity}' if identity else 'wallbox'
            wallbox.write_listener = monitor.watch(driver_key, 'wallbox', child.config.options.get('vehicle_name'),
                                                   wallbox.info.identifier, wallbox.write_durability)
