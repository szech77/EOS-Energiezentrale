"""Every write path reports the commands it sent, and reporting changes nothing about them."""
from contextlib import contextmanager
import json
import socket
from threading import Thread
from unittest.mock import Mock, patch

import pytest

from custom_components.eos_energiezentrale.energy.control.drivers import WALLBOX_DRIVERS
from custom_components.eos_energiezentrale.energy.plugins import (
    deye_modbus, fronius_modbus, huawei_modbus, sma_modbus, victron_modbus,
)
from custom_components.eos_energiezentrale.energy.plugins.solarassistant import SETTING_DOMAINS
from custom_components.eos_energiezentrale.energy.plugins.solaredge_ha import SETTINGS as SOLAREDGE_SETTINGS
from custom_components.eos_energiezentrale.energy.plugins._transport.modbus_tcp import ModbusTCP, register_value
from custom_components.eos_energiezentrale.energy.plugins.goe_http_v2 import GoEAPIError
from custom_components.eos_energiezentrale.energy.plugins.nrgkick_local import NRGkickAPIError
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand
from custom_components.eos_energiezentrale.energy.sdk.device_io import ScopedHardwareAdapter
from custom_components.eos_energiezentrale.energy.sdk.write_report import entity_names, report_write

from helpers import goe, nrgkick
from helpers.common import NOW, ROOT
from helpers.deye_modbus import deye
from helpers.fronius_modbus import inverter
from helpers.huawei_modbus import huawei
from helpers.sma_modbus import sma
from helpers.solarassistant import Rig
from helpers.victron_modbus import command, gx


def listen(driver):
    """The commands the driver reports as [(setting, value)]."""
    reported = []
    driver.write_listener = lambda setting, value: reported.append((setting, value))
    return reported


def broken(*_):
    raise RuntimeError('private-detail')


def test_the_entity_adapter_reports_what_reached_or_may_have_reached_the_device():
    ha = Mock(shadow=False)
    scope = ScopedHardwareAdapter(ha)
    scope.bind(['number.limit'])
    reported = []
    scope.on_write = lambda *values: reported.append(values)
    scope.set('number.limit', 100)
    ha.set.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        scope.set('number.limit', 200)
    ha.set.side_effect = ConnectionError
    with pytest.raises(ConnectionError):
        scope.set('number.limit', 300)
    assert reported == [('number.limit', 100), ('number.limit', 200)]
    # Shadow mode only records the command: no write, also when recording times out.
    ha.shadow, ha.set.side_effect = True, None
    scope.set('number.limit', 400)
    assert len(reported) == 2 and ha.set.call_count == 4


def test_a_failing_listener_never_disturbs_the_command(caplog):
    ha = Mock(shadow=False)
    scope = ScopedHardwareAdapter(ha)
    scope.bind(['number.limit'])
    scope.on_write = broken
    scope.set('number.limit', 100)
    ha.set.assert_called_once_with('number.limit', 100)
    assert 'record_failed: RuntimeError' in caplog.text and 'private-detail' not in caplog.text
    report_write(None, 1)


def test_one_entity_is_named_by_its_clearest_setting():
    ids = {'mode': 'select.mode', 'setting_work_mode': 'select.mode', 'grid_charge': 'number.current',
           'setting_max_grid_charge_current': 'number.current', 'soc': 'sensor.soc', 'unused': ''}
    assert entity_names(ids) == {'select.mode': 'work_mode', 'number.current': 'max_grid_charge_current',
                                 'sensor.soc': 'soc'}


def test_entity_drivers_report_their_setting_names_and_send_the_same_commands():
    def day(listener):
        rig = Rig()
        reported = listen(rig.driver)
        if listener:
            rig.driver.write_listener = listener
        for minutes, mode, charge in ((0, 'grid_charge', 1000), (1, 'grid_charge', 1000), (20, 'block_discharge', 3000)):
            rig.at(minutes=minutes)
            rig.apply(BatteryCommand(mode, charge, 0))
        rig.release()
        return rig.writes(), reported

    writes, reported = day(None)
    assert writes and len(reported) == len(writes)
    assert [value for _, value in reported] == [value for _, value in writes]
    settings = {setting for setting, _ in reported}
    assert 'max_grid_charge_current' in settings
    assert not any(setting.startswith(('setting_', 'sensor', 'number')) or '.' in setting for setting in settings)
    assert day(broken)[0] == writes and day(lambda *_: None)[0] == writes


@pytest.mark.parametrize('site,commands', [
    (lambda: deye(export=True), [BatteryCommand('grid_charge', 1200), BatteryCommand('limits', 3000, 3000)]),
    (lambda: huawei(export=True), [BatteryCommand('grid_charge', 1200), BatteryCommand('limits', 3000, 3000)]),
    (gx, [command(), command('block_discharge')]),
    (inverter, [BatteryCommand('limits', 1000, 500), BatteryCommand('grid_charge', 800)]),
    (lambda: sma(remote_control=True, grid_charge_supported=True),
     [BatteryCommand('limits', 1000, 500), BatteryCommand('grid_charge', 800)]),
], ids=['deye_modbus', 'huawei_modbus', 'victron_modbus', 'fronius_modbus', 'sma_modbus'])
def test_modbus_drivers_report_every_register_write_and_send_the_same_with_a_listener(site, commands):
    def run(listener):
        with site() as opened:
            driver, server = opened[0], opened[1]
            reported = listen(driver)
            if listener:
                driver.write_listener = listener
            for item in commands:
                driver.apply(item, {})
            driver.release({})
            return list(server.writes), reported

    writes, reported = run(None)
    assert writes and len(reported) == len(writes)
    assert all(not setting.startswith('register_') for setting, _ in reported)
    assert run(broken)[0] == writes


def test_reported_register_values_are_signed_and_readable():
    assert register_value([65535]) == -1 and register_value([32767]) == 32767
    assert register_value([65535, 65336]) == -200 and register_value([1, 0]) == 65536
    with deye(export=True) as (driver, _server, _):
        reported = listen(driver)
        driver.apply(BatteryCommand('grid_charge', 2400), {})
        assert ('remote_power', '-20 %') in reported and ('remote_mode', 1) in reported
    with inverter() as (driver, _server):
        reported = listen(driver)
        driver.apply(BatteryCommand('limits', 2500, 5000), {})
        assert ('charge_discharge_rate', '100 % / 50 %') in reported


def test_a_rejected_modbus_write_is_not_counted():
    with deye() as (driver, server, _):
        reported = listen(driver)
        server.reject = True
        with pytest.raises(OSError):
            driver.apply(BatteryCommand('grid_charge', 1200), {})
        assert reported == []


@contextmanager
def silent_server():
    """Takes one request and closes the connection without an answer."""
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen()

    def serve():
        connection, _ = listener.accept()
        with connection:
            connection.recv(1024)

    thread = Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()
        thread.join(timeout=2)


def test_a_modbus_write_without_an_answer_counts_but_one_never_sent_does_not():
    reported = []
    with silent_server() as port:
        client = ModbusTCP('127.0.0.1', port, 1)
        client.on_write = lambda *values: reported.append(values)
        with pytest.raises(OSError):
            client.write(1109, [5])
    assert reported == [(1109, [5])]
    closed = socket.socket()
    closed.bind(('127.0.0.1', 0))
    port = closed.getsockname()[1]
    closed.close()
    client = ModbusTCP('127.0.0.1', port, 1)
    client.on_write = lambda *values: reported.append(values)
    with pytest.raises(OSError):
        client.write(1109, [5])
    assert len(reported) == 1


@pytest.mark.parametrize('helper,sleep,expected', [
    (goe, 'custom_components.eos_energiezentrale.energy.plugins.goe_http_v2.sleep',
     [('current', 16), ('enable', True), ('enable', False)]),
    (nrgkick, None, [('current', 16.0), ('enable', True), ('enable', False)]),
], ids=['goe_http_v2', 'nrgkick_local'])
def test_http_wallboxes_report_what_was_sent_and_send_the_same_with_a_listener(helper, sleep, expected):
    def run(listener):
        with helper.api() as (driver, server), patch(sleep or 'time.sleep'):
            reported = listen(driver)
            if listener:
                driver.write_listener = listener
            driver.charge(16, driver.read({}, NOW))
            driver.pause(driver.read({}, NOW))
            return list(server.writes), reported

    writes, reported = run(None)
    assert reported == expected and len(writes) == 3
    assert run(broken)[0] == writes


def test_a_rejected_goe_setting_is_not_counted():
    with goe.api() as (driver, server):
        reported = listen(driver)
        server.reject.add('amp')
        with pytest.raises(GoEAPIError):
            driver.charge(16, driver.read({}, NOW))
        # Only the independent stop that followed the rejection was accepted.
        assert reported == [('enable', False)]


@pytest.mark.parametrize('helper,error', [(goe, GoEAPIError), (nrgkick, NRGkickAPIError)],
                         ids=['goe_http_v2', 'nrgkick_local'])
def test_a_lost_http_answer_counts_and_an_unreachable_wallbox_does_not(helper, error):
    with helper.api() as (driver, _server):
        reported = listen(driver)
        sample = driver.read({}, NOW)
        answer = driver.opener.open

        def lost(request, timeout):
            answer(request, timeout=timeout).close()
            raise TimeoutError

        with patch.object(driver.opener, 'open', side_effect=lost), pytest.raises(error):
            driver.pause(sample)
        assert ('enable', False) in reported
    reported.clear()
    with pytest.raises(error):
        driver.pause(sample)
    assert reported == []


def test_a_switched_socket_is_counted_as_charging_on_and_off():
    ha = Mock(shadow=False)
    driver = WALLBOX_DRIVERS['switched_socket'](
        ha, {'switch': 'switch.socket', 'power': 'sensor.socket_power', 'current': 16, 'phases': '1'})
    reported = listen(driver)
    states = {'switch.socket': {'state': 'off'},
              'sensor.socket_power': {'state': '0', 'attributes': {'unit_of_measurement': 'W'},
                                      'last_reported': NOW.isoformat()}}
    ha.state.return_value = {'state': 'on'}
    driver.charge(16, driver.read(states, NOW))
    ha.set.assert_called_once_with('switch.socket', True)
    assert reported == [('enable', True)]


@pytest.mark.parametrize('language', ['de', 'en', 'es'])
def test_every_fixed_setting_name_has_a_text(language):
    path = ROOT / 'custom_components' / 'eos_energiezentrale' / 'energy' / 'i18n' / f'{language}.json'
    texts = json.loads(path.read_text(encoding='utf-8'))['messages']
    names = {name for plugin in (deye_modbus, fronius_modbus, huawei_modbus, sma_modbus, victron_modbus)
             for name in plugin.SETTINGS.values()}
    names |= set(SETTING_DOMAINS) | set(SOLAREDGE_SETTINGS) | {'enable', 'current', 'phases', 'simulate_unplugging', 'charging_profile',
                                     'remote_start', 'meter_config', 'power_switch', 'program', 'button', 'switch'}
    missing = []
    for name in sorted(names):
        base, _, number = name.rpartition('_')
        key = f'writes.setting.{base if number.isdigit() else name}'
        if key not in texts or number.isdigit() and '{n}' not in texts[key]:
            missing.append(name)
    assert missing == []
