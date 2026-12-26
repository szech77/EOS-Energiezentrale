"""Write monitor in Home Assistant: listen to the drivers and appliances, store, answer the panel.

The monitor only observes. Every entry point catches its own failures, so it never stops a command,
a poll or the unload of the integration.
"""
from datetime import datetime, timezone
import logging
from pathlib import Path
from time import monotonic

from ..energy.control.appliances import BUTTONS, SELECTS, domain
from ..energy.control.write_monitor import WriteMonitor, watch_controller
from ..energy.views.writes import report_request, write_report

_LOGGER = logging.getLogger(__name__)
# Counted commands are stored at most this often, and when the integration is unloaded.
FLUSH_S = 60
FILE = 'writes.sqlite3'


class WriteMonitorService:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.monitor = None
        self.task = None
        self.flushed_at = monotonic()
        try:
            self.monitor = WriteMonitor(Path(coordinator.app.config.directory) / FILE,
                                        zone=coordinator.app.config.zone)
            watch_controller(self.monitor, coordinator.app)
        except Exception as error:  # Observation only: the integration runs without it.
            _LOGGER.warning('write_monitor setup_failed: %s', type(error).__name__)

    def appliance_command(self, appliances, command):
        """A switch, program or button command of an appliance was sent (event loop)."""
        if self.monitor is None:
            return
        try:
            try:
                config = appliances.row(command.identity)['config']
            except (KeyError, ValueError):
                config = {}  # Removed while the command was on its way.
            kind = domain(command.entity)
            if command.entity == config.get('power_switch'):
                setting, value = 'power_switch', command.on
            elif kind in SELECTS:
                setting, value = 'program', command.option
            elif kind in BUTTONS:
                setting, value = 'button', True
            else:
                setting, value = 'switch', command.on
            self._watch_appliance(command.identity, config.get('name'))
            self.monitor.record(f'appliance:{command.identity}', setting, value)
        except Exception as error:  # Observation only: the command result is still adopted.
            _LOGGER.warning('write_monitor record_failed: %s', type(error).__name__)

    def _watch_appliance(self, identity, name):
        key = f'appliance:{identity}'
        known = self.monitor.devices.get(key)
        if known is None or name is not None and known['name'] != name:
            self.monitor.watch(key, 'appliance', name)

    def schedule(self):
        """Store in the background when due (event loop)."""
        if self.monitor is None or self.coordinator.closing:
            return
        try:
            appliances = self.coordinator.appliances.appliances
            for row in (getattr(appliances, 'rows', None) or ()):
                self._watch_appliance(row['config']['id'], row['config']['name'])
        except Exception as error:
            _LOGGER.warning('write_monitor watch_failed: %s', type(error).__name__)
        if (self.task is None or self.task.done()) and monotonic() - self.flushed_at >= FLUSH_S:
            self.flushed_at = monotonic()
            self.task = self.coordinator.hass.async_create_background_task(self.async_flush(), 'EOS write monitor')

    async def async_flush(self):
        """Store the counted commands (also called when the integration is unloaded)."""
        if self.monitor is None:
            return
        try:
            await self.coordinator.hass.async_add_executor_job(self.monitor.flush)
        except Exception as error:  # Observation only: unloading must not fail.
            _LOGGER.warning('write_monitor store_failed: %s', type(error).__name__)

    async def async_request(self, values):
        """The report of one device for the panel."""
        if self.monitor is None:
            raise ValueError('The write monitor is not available')
        now, zone = datetime.now(timezone.utc), self.coordinator.app.config.zone
        _, _, device = report_request(values, now, zone)

        def build():
            data = self.monitor.read(lambda keys, totals: device)
            return write_report(data, values, now, zone)
        return await self.coordinator.hass.async_add_executor_job(build)

    def diagnostics(self):
        """Counts per numbered device and setting, without names, values or keys (file access)."""
        if self.monitor is None:
            return {'status': 'unavailable'}
        try:
            now, zone = datetime.now(timezone.utc), self.coordinator.app.config.zone
            data = self.monitor.read()
            devices = []
            for index, key in enumerate(data['devices'], 1):
                report = write_report(self.monitor.read(lambda keys, totals, key=key: key), {}, now, zone)
                devices.append({'device': index, 'kind': key.split(':', 1)[0],
                                'settings': {row['setting']: {'today': row['today'], 'days_30': row['month'],
                                                              'changed_30': row['changed'],
                                                              'peak_hour': row['peak_hour']}
                                             for row in report['rows']}})
            return {'status': data['status'], 'devices': devices}
        except Exception as error:  # The rest of the diagnostics file must still be written.
            _LOGGER.warning('write_monitor diagnostics_failed: %s', type(error).__name__)
            return {'status': 'unavailable'}
