"""Search for SMA devices: one multicast question, only real answers of the local network count."""
import asyncio
import socket
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.eos_energiezentrale.bridge import speedwire

ANSWER = speedwire.ANSWER + bytes(20)


@pytest.fixture
def device(monkeypatch):
    """An SMA device on this machine that answers a question with ``replies``."""
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(('127.0.0.1', 0))
    server.settimeout(5)
    monkeypatch.setattr(speedwire, 'TARGET', server.getsockname())
    monkeypatch.setattr(speedwire, 'SEARCH_S', 0.2)
    monkeypatch.setattr(speedwire, 'REPEAT_S', 0.05)
    questions, threads = [], []

    def answer(*replies, ignore=0):
        def serve():
            try:
                while True:
                    data, peer = server.recvfrom(1500)
                    questions.append(data)
                    for reply in replies if len(questions) > ignore else ():
                        server.sendto(reply, peer)
            except OSError:
                return
        threads.append(Thread(target=serve, daemon=True))
        threads[-1].start()
        return questions
    yield answer
    # Closing alone does not wake a blocked receiver on every system.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as wake:
        address = server.getsockname()
        server.settimeout(0.01)
        server.close()
        wake.sendto(b'', address)
    for thread in threads:
        thread.join(timeout=1)


def test_a_device_that_answers_twice_is_found_once(device):
    questions = device(ANSWER, ANSWER)
    assert speedwire.search() == ['127.0.0.1']
    assert set(questions) == {bytes.fromhex('534d4100000402a0ffffffff0000002000000000')}


def test_a_lost_question_is_repeated(device):
    device(ANSWER, ignore=1)
    assert speedwire.search() == ['127.0.0.1']


# The question itself, measurements of an energy meter, a cut answer and nothing.
@pytest.mark.parametrize('reply', [speedwire.REQUEST, bytes.fromhex('534d4100000402a000000001024400106069'),
                                   speedwire.ANSWER[:-1], b''])
def test_other_packets_are_no_device(device, reply):
    device(reply)
    assert speedwire.search() == []


def test_a_flood_of_packets_ends_the_search(device, monkeypatch):
    monkeypatch.setattr(speedwire, 'MAX_PACKETS', 5)
    monkeypatch.setattr(speedwire, 'SEARCH_S', 30)
    device(*[b'x'] * 50)
    assert speedwire.search() == []


def test_without_a_network_nothing_is_found_and_nothing_fails(monkeypatch):
    def unreachable(*args):
        raise OSError('Network is unreachable')
    monkeypatch.setattr(speedwire.socket, 'socket', unreachable)
    assert speedwire.search() == []


def test_an_adapter_that_fails_does_not_stop_the_others(device):
    device(ANSWER)
    # 192.0.2.1 (documentation range) is no address of this machine.
    assert speedwire.search(['192.0.2.1', '127.0.0.1']) == ['127.0.0.1']
    assert speedwire.search(['192.0.2.1']) == []


def adapter(address, *, enabled=True, default=False):
    return {'name': address, 'index': 1, 'auto': default, 'default': default, 'enabled': enabled, 'ipv6': [],
            'ipv4': [{'address': address, 'network_prefix': 24}]}


@pytest.mark.parametrize('adapters, expected', [
    ([adapter('192.168.1.2', default=True), adapter('172.30.32.1', enabled=False)], [None]),
    ([adapter('192.168.1.2', default=True), adapter('192.168.2.2'), adapter('127.0.0.1')], ['192.168.1.2', '192.168.2.2'])])
def test_the_adapters_enabled_in_home_assistant_are_asked(adapters, expected):
    with patch('homeassistant.components.network.async_get_adapters', AsyncMock(return_value=adapters)):
        assert asyncio.run(speedwire.async_sources(None)) == expected


def test_devices_of_the_dhcp_discovery_and_answers_are_listed_once():
    async def job(function, *args):
        return function(*args)
    rows = [SimpleNamespace(ip=ip, macaddress=mac) for ip, mac in (
        ('192.168.1.31', '0015bb000001'), ('192.168.1.9', '0040ad000002'), ('192.168.1.5', 'aabbcc000003'), ('fe80::1', '0015bb000004'))]
    hass = SimpleNamespace(config=SimpleNamespace(components={'dhcp'}), async_add_executor_job=job)
    # The packages of the DHCP integration are no test requirement; it is only imported where it is loaded.
    helpers = SimpleNamespace(async_discovered_service_info=lambda _hass: rows)
    with patch.dict('sys.modules', {'homeassistant.components.dhcp': SimpleNamespace(helpers=helpers),
                                    'homeassistant.components.dhcp.helpers': helpers}), \
            patch.object(speedwire, 'async_sources', AsyncMock(return_value=[None])), \
            patch.object(speedwire, 'search', return_value=['192.168.1.31', '192.168.1.40']):
        assert asyncio.run(speedwire.async_search(hass)) == ['192.168.1.9', '192.168.1.31', '192.168.1.40']
        hass.config.components = set()
        assert asyncio.run(speedwire.async_search(hass)) == ['192.168.1.31', '192.168.1.40']
