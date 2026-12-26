"""The write monitor inside Home Assistant: real plugins, unload and restart, panel and diagnostics."""
from datetime import timedelta
import json
from unittest.mock import patch

from custom_components.eos_energiezentrale.coordinator import EnergyCoordinator
from custom_components.eos_energiezentrale.diagnostics import async_get_config_entry_diagnostics
from custom_components.eos_energiezentrale.energy.plugins.fronius import Fronius
from helpers.common import NOW, ROOT
from helpers.homeassistant import HomeAssistantCase, WebSocketClient
from helpers.shadow import ShadowSite


class WriteMonitorTests(HomeAssistantCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client = WebSocketClient(self.hass)

    def start(self, name='site'):
        """A coordinator around a real controller with real plugins over a fake Home Assistant."""
        site = ShadowSite(self.directory / name, vehicle_name='private-car-name')
        site.app.config.directory = self.directory
        self.entry.runtime_data = EnergyCoordinator(self.hass, self.entry, site.app)
        site.app.set_control(battery=True, vehicle=True)
        return self.entry.runtime_data, site

    def charge(self, site):
        site.settings(fast=True)
        for seconds in (0, 134):
            # The coordinator reads EOS in a real installation; here the plan is given.
            site.app.plan = site.plan(NOW + timedelta(seconds=seconds))
            site.tick(seconds)
        return len(site.ha.writes)

    async def writes(self, **values):
        answer = await self.client.request('writes', values)
        self.assertTrue(answer['success'], answer)
        return answer['result']

    async def test_every_command_is_stored_on_unload_and_shown_after_a_restart(self):
        coordinator, site = self.start()
        # The warning about frequent writes counts per local day.
        self.assertEqual(coordinator.write_monitor.monitor.zone, coordinator.app.config.zone)
        self.assertGreater(self.charge(site), 1)
        await coordinator.async_stop()
        sent = len(site.ha.writes)  # Includes the release on unload.
        coordinator, _ = self.start('again')
        report = await self.writes(period='year')
        self.assertEqual(report['status'], 'ok')
        self.assertEqual({row['key'] for row in report['devices']}, {'battery:primary', 'wallbox'})
        counted = 0
        for device in report['devices']:
            rows = (await self.writes(period='year', device=device['key']))['rows']
            counted += sum(row['month'] for row in rows)
        self.assertEqual(counted, sent)
        wallbox = await self.writes(device='wallbox')
        self.assertEqual(wallbox['devices'][1]['name'], 'private-car-name')
        self.assertIn('current', {row['setting'] for row in wallbox['rows']})
        self.assertEqual(wallbox['rows'][0]['durability'], {'kind': 'unknown'})

    async def test_counts_are_stored_in_the_background_at_most_once_a_minute(self):
        coordinator, site = self.start()
        self.charge(site)
        service = coordinator.write_monitor
        service.schedule()
        await self.settle()
        self.assertFalse(service.monitor.log.path.exists())
        service.flushed_at -= 61
        service.schedule()
        await self.settle()
        self.assertTrue(service.monitor.log.path.exists())
        task = service.task
        service.schedule()
        self.assertIs(service.task, task)

    async def test_the_diagnostics_number_devices_and_keep_names_and_entities_private(self):
        coordinator, site = self.start()
        self.charge(site)
        await self.poll(coordinator)
        report = (await async_get_config_entry_diagnostics(self.hass, self.entry))['write_monitor']
        self.assertEqual(report['status'], 'ok')
        self.assertEqual([(row['device'], row['kind']) for row in report['devices']],
                         [(1, 'battery'), (2, 'wallbox')])
        settings = report['devices'][1]['settings']
        self.assertEqual(set(settings['current']), {'today', 'days_30', 'changed_30', 'peak_hour'})
        text = json.dumps(report)
        for private in ('private-car-name', 'number.', 'switch.', 'select.', *Fronius.defaults.values()):
            if private:
                self.assertNotIn(private, text)

    async def test_a_damaged_file_leaves_control_and_the_integration_running(self):
        (self.directory / 'writes.sqlite3').write_bytes(b'damaged' * 200)
        coordinator, site = self.start()
        self.assertGreater(self.charge(site), 1)
        await self.poll(coordinator)
        report = await self.writes()
        self.assertEqual((report['status'], report['rows']), ('unreadable', []))
        await coordinator.async_stop()
        self.assertEqual((self.directory / 'writes.sqlite3').read_bytes(), b'damaged' * 200)

    async def test_without_the_monitor_the_integration_still_works_and_says_so(self):
        with patch('custom_components.eos_energiezentrale.bridge.write_monitor.WriteMonitor',
                   side_effect=OSError('private-path')):
            coordinator, site = self.start()
        self.assertGreater(self.charge(site), 1)
        await self.poll(coordinator)
        answer = await self.client.request('writes', {})
        self.assertEqual(answer['error']['code'], 'invalid_writes_report')
        self.assertEqual((await async_get_config_entry_diagnostics(self.hass, self.entry))['write_monitor'],
                         {'status': 'unavailable'})
        await coordinator.async_stop()

    async def test_invalid_requests_are_rejected_without_repeating_them(self):
        self.start()
        for values in ({'period': 'private-period'}, {'date': 'private-date'}, {'unknown': 1}):
            answer = await self.client.request('writes', values)
            self.assertEqual(answer['error']['code'], 'invalid_writes_report')
            self.assertNotIn('private-', str(answer))

    async def test_a_report_that_cannot_be_built_is_reported_with_its_own_texts(self):
        coordinator, _ = self.start()
        with patch.object(coordinator.write_monitor.monitor, 'read', side_effect=OSError('private-path')):
            answer = await self.client.request('writes', {})
            self.assertEqual(answer['error']['code'], 'writes_unavailable')
            self.assertEqual((await async_get_config_entry_diagnostics(self.hass, self.entry))['write_monitor'],
                             {'status': 'unavailable'})
        for language in ('de', 'en', 'es'):
            path = ROOT / 'custom_components' / 'eos_energiezentrale' / 'energy' / 'i18n' / f'{language}.json'
            texts = json.loads(path.read_text(encoding='utf-8'))['messages']
            for key in ('action.writes', 'error.invalid_writes_report', 'error.writes_unavailable'):
                self.assertIn(key, texts)
