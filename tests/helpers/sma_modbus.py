"""Shared test helpers (sma_modbus); no tests are defined here."""
from contextlib import contextmanager
import socketserver
import struct
from threading import Thread

from custom_components.eos_energiezentrale.energy.control.drivers import BATTERY_DRIVERS, INVERTER_DRIVERS

from helpers.fronius_modbus import receive

NAN = 0x80000000
UNSIGNED_NAN = 0xFFFFFFFF
STATUS_NAN = 0x00FFFFFD
# A made-up Sunny Tripower Smart Energy with two PV inputs, charging its battery.
HYBRID = {30051: 8009, 30201: 307, 30773: 500, 30775: -50, 30843: -4000, 30845: 40, 30847: 100, 30849: 200,
          30851: 20000, 30865: 0, 30867: 10, 30961: 300, 30967: NAN, 31391: 307, 31393: 850, 31395: 0,
          40189: 10000, 40191: 10000}
# A Sunny Boy Storage discharging; it has no PV inputs.
STORAGE = {30051: 8007, 30201: 307, 30773: NAN, 30775: 1500, 30843: 4000, 30845: 60, 30847: 100, 30849: 200,
           30851: 40000, 30865: 200, 30867: 0, 31391: 307, 31393: 0, 31395: 1560, 40189: 3680, 40191: 3900}
# A Sunny Boy without battery and energy meter.
PV = {30051: 8001, 30201: 307, 30773: 1000, 30775: 1900, 30865: NAN, 30867: NAN, 30961: 950}


# Write-only settings of the battery management.
SETTINGS = (40149, 40151, 40236, 40793, 40795, 40797, 40799, 40801)


class Device(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Like an SMA inverter: 32-bit values, NaN for unknown registers inside a block that contains a
    known one, exception 2 for a block without any, and only unit 3 answers. Settings are taken
    one by one and read back as NaN."""
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, values):
        super().__init__(('127.0.0.1', 0), Request)
        self.values = dict(values)
        self.requests = []
        self.writes = []
        # Start address of a block -> exception code the device answers with.
        self.errors = {}
        # +1: a negative setpoint charges the battery, -1: it discharges, 0: no reaction.
        self.reaction = 1
        self.setpoint = 0
        self.active = False

    def follow(self, address, value):
        """The setpoint takes effect at once: it is the battery power, PV lowers the power from the grid."""
        if address == 40149:
            self.setpoint = value - 0x100000000 if value >= NAN else value
        elif address == 40151 and self.reaction and (value == 802 or self.active):
            self.active = value == 802
            battery = -self.setpoint * self.reaction if value == 802 else 0
            solar = sum(self.values.get(key, 0) for key in (30773, 30961) if self.values.get(key, NAN) != NAN)
            self.values.update({30775: solar - battery, 31393: max(0, battery), 31395: max(0, -battery)})


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(1)
        while True:
            try:
                transaction, _, length, unit = struct.unpack('>HHHB', receive(self.request, 7))
                request = receive(self.request, length - 1)
            except OSError:
                return
            pdu = self.answer(unit, request)
            self.request.sendall(struct.pack('>HHHB', transaction, 0, len(pdu) + 1, unit) + pdu)

    def answer(self, unit, request):
        function, (address, count) = request[0], struct.unpack('>HH', request[1:5])
        self.server.requests.append((function, address, count))
        values = self.server.values
        code = self.server.errors.get(address)
        if function == 16:
            if code is None and (unit != 3 or address not in SETTINGS or count != 2):
                code = 2
            if code is not None:
                return bytes([144, code])
            value = struct.unpack('>I', request[6:10])[0]
            self.server.writes.append((address, value))
            self.server.follow(address, value)
            return request[:5]
        if code is None and (unit != 3 or not any(address <= key < address + count for key in values)):
            code = 2
        if function != 3 or code is not None:
            return bytes([function | 128, code or 1])
        words = []
        for register in range(address, address + count, 2):
            value = values.get(register, NAN) & 0xFFFFFFFF
            words += [value >> 16, value & 0xFFFF]
        return bytes([3, count * 2]) + struct.pack(f'>{count}H', *words)


@contextmanager
def sma(values=HYBRID, kind='battery', grid=True, **options):
    with Device(values) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        registry = BATTERY_DRIVERS if kind == 'battery' else INVERTER_DRIVERS
        driver = registry['sma_modbus'](None, {'host': '127.0.0.1', 'port': server.server_address[1],
                                               'grid_meter_enabled': grid, **options})
        try:
            yield driver, server
        finally:
            driver.client.close()
            server.shutdown()
            thread.join(timeout=2)
