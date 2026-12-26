"""Bounded synchronous Modbus TCP transport (FC03/FC16), used in the HA executor."""
import socket
import struct
import ipaddress
import re
from time import monotonic, sleep

from ...sdk import report_write

# Some devices (e.g. Victron GX) acknowledge a write before the new value can be read back.
CONFIRM_TIMEOUT = 1.0
CONFIRM_INTERVAL = 0.1


class ModbusError(OSError):
    """Transport, protocol or device confirmation failed.

    ``reason`` is a fixed code for diagnostics: ``rejected`` (Modbus exception response),
    ``not_acknowledged``, ``readback_mismatch``, ``invalid_response`` or ``connection_closed``.
    """

    def __init__(self, message, *, exception_code=None, reason=None):
        super().__init__(message)
        self.exception_code = exception_code
        self.reason = reason


def register_value(words):
    """The signed number a register write sent: one word, or two words (high word first)."""
    number = words[0] if len(words) == 1 else words[0] << 16 | words[1]
    return number - (1 << 16 * len(words)) if number >= 1 << 16 * len(words) - 1 else number


def checked_host(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if (len(host)>253 or not all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?',label)
                                    for label in host.split('.'))):
            raise ValueError('Modbus host must be an IP address or hostname') from None
    return host


class ModbusTCP:
    """One kept connection per device; it is opened again after any transport failure.

    A read that times out is sent once more on a new connection before the timeout is
    reported; a write is never repeated after a timeout.

    Opening a connection for every request burdens small servers such as the Victron GX,
    whose Modbus service also serves other clients.
    """

    def __init__(self, host, port, unit, timeout=3, connect_delay=0, confirm_timeout=None, confirm_interval=None):
        self.host, self.port, self.unit, self.timeout = host, port, unit, timeout
        # Devices that apply a setting late (e.g. a Huawei SDongle) get a longer read-back window.
        self.confirm_timeout, self.confirm_interval = confirm_timeout, confirm_interval
        # Some devices (e.g. Huawei SUN2000) ignore requests sent right after connecting.
        self.connect_delay = connect_delay
        self.transaction = 0
        self._connection = None
        # Counts opened connections; a new one can mean a restarted device.
        self.opened = 0
        #: Called with (address, words) after a write the device acknowledged or may have received.
        self.on_write = None
        # True once the last request left this host completely.
        self._sent = False

    @property
    def connected(self):
        return self._connection is not None

    def close(self):
        connection, self._connection = self._connection, None
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass

    def __del__(self):
        self.close()

    @staticmethod
    def _receive(connection, size, deadline):
        result = bytearray()
        while len(result) < size:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Modbus response deadline exceeded")
            connection.settimeout(remaining)
            chunk = connection.recv(size - len(result))
            if not chunk:
                raise ModbusError("Modbus connection closed before response completed", reason="connection_closed")
            result.extend(chunk)
        return bytes(result)

    def _exchange(self, function, payload):
        self.transaction = (self.transaction + 1) % 65536
        pdu = bytes([function]) + payload
        header = struct.pack(">HHHB", self.transaction, 0, len(pdu) + 1, self.unit)
        kept = self._connection is not None
        if not kept:
            self._connection = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self.opened += 1
            if self.connect_delay:
                sleep(self.connect_delay)
        connection = self._connection
        deadline = monotonic() + self.timeout
        try:
            connection.settimeout(self.timeout)
            connection.sendall(header + pdu)
            self._sent = True
            first = self._receive(connection, 7, deadline)
        except (ConnectionError, ModbusError) as error:
            self.close()
            # A kept connection the device closed while idle is opened again once; the
            # request never reached the device, and register writes are idempotent anyway.
            if kept and (isinstance(error, ConnectionError) or error.reason == "connection_closed"):
                self._sent = False
                return None
            raise
        except BaseException:
            self.close()
            raise
        try:
            transaction, protocol, size, unit = struct.unpack(">HHHB", first)
            if (transaction != self.transaction or protocol != 0 or unit != self.unit
                    or not 2 <= size <= 254):
                raise ModbusError("Invalid Modbus response header", reason="invalid_response")
            return self._receive(connection, size - 1, deadline)
        except BaseException:
            # The stream position is unknown after a broken response.
            self.close()
            raise

    def _request(self, function, payload):
        response = self._exchange(function, payload)
        if response is None:
            response = self._exchange(function, payload)
        if response[0] == function | 0x80:
            raise ModbusError("Modbus device rejected request",
                              exception_code=response[1] if len(response) == 2 else None, reason="rejected")
        if response[0] != function:
            raise ModbusError("Unexpected Modbus response function", reason="invalid_response")
        return response[1:]

    def read(self, address, count):
        if not 1 <= count <= 125 or not 0 <= address <= 65536 - count:
            raise ValueError("Invalid Modbus read range")
        payload = struct.pack(">HH", address, count)
        try:
            response = self._request(3, payload)
        except TimeoutError:
            # A busy server (e.g. a Victron GX shared with other clients) sometimes misses
            # one deadline. A read has no effect, so it is sent once more on a new
            # connection; the timed-out one is already closed, so a late answer to it can
            # never be taken for this one. Writes are not repeated.
            response = self._request(3, payload)
        if len(response) != 1 + count * 2 or response[0] != count * 2:
            raise ModbusError("Invalid Modbus register response", reason="invalid_response")
        return list(struct.unpack(">" + "H" * count, response[1:]))

    def send(self, address, values):
        """Write registers without reading them back, for devices whose settings are write-only."""
        if not 1 <= len(values) <= 123 or not 0 <= address <= 65536 - len(values):
            raise ValueError("Invalid Modbus write range")
        data = struct.pack(">" + "H" * len(values), *values)
        expected = struct.pack(">HH", address, len(values))
        self._sent = False
        try:
            response = self._request(16, expected + bytes([len(data)]) + data)
        except BaseException as error:
            # A lost answer may follow a write that arrived; a rejected one changed nothing.
            if self._sent and getattr(error, "reason", None) != "rejected":
                report_write(self.on_write, address, list(values))
            raise
        report_write(self.on_write, address, list(values))
        if response != expected:
            raise ModbusError("Modbus write was not acknowledged", reason="not_acknowledged")

    def write(self, address, values):
        self.send(address, values)
        # Read back until the device reports the value, bounded in time; never accept a different value.
        deadline = monotonic() + (CONFIRM_TIMEOUT if self.confirm_timeout is None else self.confirm_timeout)
        while self.read(address, len(values)) != list(values):
            if monotonic() >= deadline:
                raise ModbusError("Modbus register did not confirm requested value", reason="readback_mismatch")
            sleep(CONFIRM_INTERVAL if self.confirm_interval is None else self.confirm_interval)
