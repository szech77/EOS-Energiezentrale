"""Search for SMA devices in the local network: known to Home Assistant's DHCP discovery or answering a question.

The question is SMA's "Speedwire Device Discovery": one multicast packet, answered by every SMA device in
the same network segment. Home Assistant has shared discovery services only for other protocols (mDNS, SSDP,
DHCP), so it is sent from sockets of its own, on the network adapters enabled in Home Assistant.

It is asked only while the pages of an SMA device are shown and Home Assistant does not know its address.
The addresses are suggestions for the form: nothing is saved without the user.
"""
import ipaddress
import logging
import selectors
import socket
from time import monotonic

_LOGGER = logging.getLogger(__name__)

TARGET = ('239.12.255.254', 9522)
REQUEST = bytes.fromhex('534d4100000402a0ffffffff0000002000000000')
# "SMA\0", tag 0x02A0 with group 1, then the discovery tag; the rest of an answer is not needed.
ANSWER = bytes.fromhex('534d4100000402a000000001000200000001')
# UDP may lose a packet, so the question is sent twice within the whole search time.
SEARCH_S = 1.5
REPEAT_S = 0.5
MAX_DEVICES = 32
MAX_PACKETS = 256
# Address ranges of SMA network adapters (start of the MAC address, as Home Assistant's DHCP writes it).
MAC_PREFIXES = ('0015bb', '0040ad')
# Source of a question that the system chooses itself: its socket is not bound to an address.
DEFAULT_ROUTE = None


async def async_search(hass):
    """Addresses of SMA devices: seen by Home Assistant's DHCP discovery, or answering the question."""
    found = {*seen_by_dhcp(hass), *await hass.async_add_executor_job(search, await async_sources(hass))}
    return sorted(found, key=ipaddress.ip_address)


def seen_by_dhcp(hass):
    if 'dhcp' not in hass.config.components:
        return []
    from homeassistant.components.dhcp.helpers import async_discovered_service_info
    return [row.ip for row in async_discovered_service_info(hass)
            if row.macaddress.startswith(MAC_PREFIXES) and is_private_ipv4(row.ip)]


async def async_sources(hass):
    """Own addresses to ask from: the adapters enabled in Home Assistant, by default the default route."""
    from homeassistant.components import network
    adapters = await network.async_get_adapters(hass)
    if network.async_only_default_interface_enabled(adapters):
        return [DEFAULT_ROUTE]
    return [str(address) for address in network.async_get_enabled_source_ips_from_adapters(adapters)
            if address.version == 4 and not address.is_loopback]


def is_private_ipv4(address):
    try:
        return ipaddress.IPv4Address(address).is_private
    except ValueError:
        return False


def search(sources=(DEFAULT_ROUTE,)):
    """IPv4 addresses of the SMA devices that answer (executor); empty when none does."""
    found = set()
    with selectors.DefaultSelector() as selector:
        try:
            for source in sources:
                _open(selector, source)
            start = monotonic()
            questions = [start, start + REPEAT_S]
            packets = 0
            while selector.get_map() and packets < MAX_PACKETS and len(found) < MAX_DEVICES:
                now = monotonic()
                if now >= start + SEARCH_S:
                    break
                if questions and now >= questions[0]:
                    questions.pop(0)
                    _ask(selector)
                for key, _events in selector.select(max(min([start + SEARCH_S, *questions]) - now, 0)):
                    packets += 1
                    try:
                        data, (address, _port) = key.fileobj.recvfrom(1500)
                    except OSError:
                        continue
                    if data.startswith(ANSWER) and is_private_ipv4(address):
                        found.add(address)
        finally:
            for key in list(selector.get_map().values()):
                key.fileobj.close()
    return sorted(found, key=ipaddress.ip_address)


def _open(selector, source):
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        # Stay in the local network segment.
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        if source is not DEFAULT_ROUTE:
            sock.bind((source, 0))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(source))
        selector.register(sock, selectors.EVENT_READ)
    except OSError as error:
        # The other adapters are still asked.
        _LOGGER.debug('SMA device search not possible on one adapter: %s', type(error).__name__)
        if sock is not None:
            sock.close()


def _ask(selector):
    for key in list(selector.get_map().values()):
        try:
            key.fileobj.sendto(REQUEST, TARGET)
        except OSError as error:
            # Without a route for multicast the address is typed in as before.
            _LOGGER.debug('SMA device search failed: %s', type(error).__name__)
