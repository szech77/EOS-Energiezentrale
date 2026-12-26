"""Shadow mode (Probebetrieb) in Home Assistant: sensor per area, panel request and diagnostics."""
import importlib
import json
from threading import Event, RLock, Thread
from time import monotonic
from unittest.mock import AsyncMock, Mock

from homeassistant.const import EntityCategory

from custom_components.eos_energiezentrale.diagnostics import async_get_config_entry_diagnostics
from custom_components.eos_energiezentrale.sensor import ShadowSensor
from helpers.common import ROOT
from helpers.homeassistant import HomeAssistantCase, WebSocketClient

INTEGRATION = ROOT / 'custom_components' / 'eos_energiezentrale'
COMMAND = {'mode': 'GRID_SUPPORT_IMPORT', 'at': '2026-12-19T10:00:00+00:00',
           'text': 'GRID_SUPPORT_IMPORT · fronius_mode=2, fronius_power=3000',
           'writes': {'number.fronius_power': '3000', 'select.fronius_mode': '2'}}


def view(area, *, active=True, last=COMMAND, **values):
    return {'available': True, 'direct': False, 'active': active, 'version': 1, 'cycle_at': None,
            'cycle_writes': 2, 'last': last, **values}


class ShadowDisplay(HomeAssistantCase):
    def controller(self):
        coordinator, app = super().controller()
        app.controllers = []
        app.shadow_view.side_effect = lambda commands=False: {
            'battery': view('battery', **({'commands': [{'mode': COMMAND['mode'], 'writes': COMMAND['writes'], 'at': COMMAND['at'],
                                                         'last': COMMAND['at'], 'count': 3}]}
                                           if commands else {})),
            'vehicle': {'available': False, 'direct': True, 'active': False, 'version': 0, 'cycle_at': None,
                        'cycle_writes': None, 'last': None, **({'commands': []} if commands else {})}}
        return coordinator, app

    async def sensors(self, coordinator):
        await self.poll(coordinator)
        coordinator.data = {**coordinator.data, 'shadow': coordinator.app.shadow_view()}
        module = importlib.import_module('custom_components.eos_energiezentrale.sensor')
        added = []
        await module.async_setup_entry(self.hass, self.entry, lambda entities, config_subentry_id=None: added.extend(entities))
        return [entity for entity in added if isinstance(entity, ShadowSensor)]

    async def test_a_sensor_exists_only_for_an_area_that_can_run_in_shadow_mode(self):
        coordinator, _ = self.controller()
        sensors = await self.sensors(coordinator)
        assert [sensor.key for sensor in sensors] == ['shadow_battery']

    async def test_the_sensor_shows_the_last_wanted_command_and_is_small(self):
        coordinator, _ = self.controller()
        sensor, = await self.sensors(coordinator)
        assert sensor.available is True
        assert sensor.native_value == COMMAND['text'] and len(sensor.native_value) <= 255
        assert sensor.extra_state_attributes == {'mode': 'GRID_SUPPORT_IMPORT', 'since': COMMAND['at'],
                                                 'writes': COMMAND['writes']}
        assert sensor.entity_category == EntityCategory.DIAGNOSTIC
        assert sensor.device_class is None and sensor.state_class is None and sensor.native_unit_of_measurement is None

    async def test_repeated_cycles_do_not_change_what_the_recorder_stores(self):
        coordinator, app = self.controller()
        sensor, = await self.sensors(coordinator)
        before = (sensor.native_value, sensor.extra_state_attributes)
        # Count, repeat time and cycle of the panel's list are not part of the sensor.
        app.shadow_view.side_effect = lambda commands=False: {'battery': view('battery', version=9, cycle_at='later')}
        coordinator.data = {**coordinator.data, 'shadow': app.shadow_view()}
        assert (sensor.native_value, sensor.extra_state_attributes) == before

    async def test_the_sensor_is_unavailable_outside_shadow_mode_and_unknown_before_the_first_command(self):
        coordinator, app = self.controller()
        sensor, = await self.sensors(coordinator)
        for data, available, value in (({'shadow': {'battery': view('battery', active=False)}}, False, COMMAND['text']),
                                       ({'shadow': {'battery': view('battery', last=None)}}, True, None),
                                       ({'shadow': {}}, False, None), ({}, False, None), (None, False, None)):
            coordinator.data = data
            with self.subTest(data=data):
                assert sensor.available is available and sensor.native_value == value
        coordinator.data = {'shadow': {'battery': view('battery')}}
        coordinator.closing = True
        assert sensor.available is False

    async def test_the_sensor_has_a_translated_name_on_the_hub_and_on_its_own_device(self):
        coordinator, _ = self.controller()
        sensor, = await self.sensors(coordinator)
        assert sensor.translation_key in ('shadow_battery', 'own_shadow_battery')
        for lang in ('de', 'en', 'es'):
            names = json.loads((INTEGRATION / 'translations' / f'{lang}.json').read_text(encoding='utf-8'))['entity']['sensor']
            for key in ('shadow_battery', 'own_shadow_battery', 'shadow_vehicle', 'own_shadow_vehicle'):
                assert names[key]['name']

    async def test_the_panel_asks_for_the_recorded_commands(self):
        self.controller()
        answer = await WebSocketClient(self.hass).request('shadow')
        assert answer['success'] is True
        battery = answer['result']['battery']
        assert battery['active'] is True and battery['commands'][0]['count'] == 3
        assert answer['result']['vehicle']['direct'] is True

    async def test_the_panel_may_ask_for_shadow_mode_only_with_the_exact_word(self):
        coordinator, app = self.controller()
        client = WebSocketClient(self.hass)
        for values in ({'battery': 'Shadow'}, {'battery': 'on'}, {'battery': 1}, {'vehicle': None}, {'enabled': 'shadow'},
                       {'heat': 'shadow'}, {'battery': ['shadow']}):
            with self.subTest(values=values):
                answer = await client.request('control', values)
                assert answer['error']['code'] == 'invalid_settings'
        app.set_control.assert_not_called()
        answer = await client.request('control', {'battery': 'shadow', 'vehicle': False})
        assert answer['result'] == {'ok': True}
        app.set_control.assert_called_once_with(battery='shadow', vehicle=False)

    async def test_a_failing_switch_to_shadow_mode_is_reported_not_hidden(self):
        coordinator, app = self.controller()
        app.set_control.side_effect = ValueError('This device writes by itself')
        answer = await WebSocketClient(self.hass).request('control', {'battery': 'shadow'})
        assert answer['error']['code'] == 'invalid_settings'

    async def test_the_change_log_names_shadow_mode_without_calling_it_on(self):
        coordinator, _ = self.controller()
        with self.assertLogs('custom_components.eos_energiezentrale.coordinator', 'INFO') as logs:
            await coordinator.async_change(control={'battery': 'shadow', 'vehicle': True})
        text = '\n'.join(logs.output)
        assert 'area=battery state=shadow' in text and 'area=vehicle state=on' in text

    async def test_diagnostics_show_the_commands_with_the_domain_of_each_entity_but_not_its_name(self):
        coordinator, _ = self.controller()
        await self.poll(coordinator)
        diagnostics = await async_get_config_entry_diagnostics(self.hass, self.entry)
        battery = diagnostics['shadow']['battery']
        assert battery['active'] is True and battery['commands'][0]['count'] == 3
        assert battery['commands'][0]['writes'] == [{'domain': 'number', 'value': '3000'},
                                                    {'domain': 'select', 'value': '2'}]
        assert 'fronius' not in json.dumps(diagnostics['shadow'])
        assert 'last' not in battery

    async def test_diagnostics_without_a_controller_that_knows_shadow_mode_stay_empty(self):
        coordinator, app = self.controller()
        app.shadow_view.side_effect = None
        app.shadow_view.return_value = None
        await self.poll(coordinator)
        assert (await async_get_config_entry_diagnostics(self.hass, self.entry))['shadow'] == {}

    async def test_the_event_loop_never_waits_for_the_controller_lock(self):
        coordinator, app = self.controller()
        await self.poll(coordinator)
        self.entry.runtime_data = coordinator
        held, release = Event(), Event()

        def cycle():
            with app.lock:
                held.set()
                release.wait(10)
        worker = Thread(target=cycle)
        worker.start()
        try:
            assert held.wait(5)
            # Only a free event loop can run this and end the cycle the diagnostics wait for.
            self.hass.loop.call_later(.05, release.set)
            started = monotonic()
            assert (await async_get_config_entry_diagnostics(self.hass, self.entry))['shadow']
            assert monotonic() - started < 5
        finally:
            release.set()
            worker.join()

    async def test_an_entry_that_failed_to_load_still_gives_diagnostics(self):
        result = await async_get_config_entry_diagnostics(self.hass, self.entry)
        assert result['loaded'] is False
        assert (result['battery_type'], result['wallbox_type']) == (self.entry.data['battery_type'], self.entry.data['wallbox_type'])
        json.dumps(result)


def test_the_diagnostics_list_the_starts_recorded_for_appliances_without_entity_names():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from custom_components.eos_energiezentrale.diagnostics import shadow_diagnostics
    from custom_components.eos_energiezentrale.energy.control.shadow import ShadowState
    shadow = ShadowState()
    app = SimpleNamespace(shadow=shadow, lock=RLock(), shadow_view=lambda commands=False: {})
    assert shadow_diagnostics(SimpleNamespace(app=app)) == {}
    shadow.record('appliances', 'select.my_dishwasher_program', 'eco_50')
    shadow.close('appliances', datetime(2026, 12, 19, 2, tzinfo=timezone.utc))
    commands = shadow_diagnostics(SimpleNamespace(app=app))['appliances']['commands']
    assert commands[0]['writes'] == [{'domain': 'select', 'value': 'eco_50'}] and 'my_dishwasher' not in str(commands)
