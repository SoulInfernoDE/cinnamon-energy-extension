"""DDC/CI access to external monitors over /dev/i2c-*.

Changing the brightness through DDC/CI changes the monitor's backlight, which
actually lowers its power draw (unlike software gamma dimming).
"""

import fcntl
import glob
import logging
import os
import threading
import time

from . import edid as edid_mod

log = logging.getLogger(__name__)

I2C_SLAVE = 0x0703
EDID_ADDR = 0x50
DDC_ADDR = 0x37
HOST_ADDR = 0x51
VCP_BRIGHTNESS = 0x10

# Delays required by the DDC/CI specification (seconds)
DELAY_AFTER_WRITE = 0.05
DELAY_BEFORE_READ = 0.04
RETRIES = 3

# i2c adapters that never carry a monitor
SKIP_ADAPTER_PREFIXES = ("SMBus", "Synopsys", "i2c-designware")


class DDCError(Exception):
    pass


def _adapter_name(bus):
    try:
        with open("/sys/bus/i2c/devices/i2c-%d/name" % bus) as f:
            return f.read().strip()
    except OSError:
        return ""


def candidate_buses():
    buses = []
    for path in glob.glob("/dev/i2c-*"):
        try:
            bus = int(path.rsplit("-", 1)[1])
        except ValueError:
            continue
        if _adapter_name(bus).startswith(SKIP_ADAPTER_PREFIXES):
            continue
        if not os.access(path, os.R_OK | os.W_OK):
            continue
        buses.append(bus)
    return sorted(buses)


def accessible():
    """True if at least one display i2c bus can be opened by this user."""
    return bool(candidate_buses())


class Bus:
    def __init__(self, number):
        self.number = number
        self.fd = os.open("/dev/i2c-%d" % number, os.O_RDWR)
        self.lock = threading.Lock()

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass

    def _address(self, addr):
        fcntl.ioctl(self.fd, I2C_SLAVE, addr)

    def read_edid(self):
        with self.lock:
            try:
                self._address(EDID_ADDR)
                os.write(self.fd, b"\x00")
                data = os.read(self.fd, 128)
            except OSError:
                return None
        return edid_mod.base_block(data)

    @staticmethod
    def _checksum(initial, data):
        value = initial
        for byte in data:
            value ^= byte
        return value

    def _write_ddc(self, payload):
        msg = bytes([HOST_ADDR, 0x80 | len(payload)]) + bytes(payload)
        msg += bytes([self._checksum(DDC_ADDR << 1, msg)])
        self._address(DDC_ADDR)
        os.write(self.fd, msg)

    def get_vcp(self, code):
        """Return (current, maximum) of a continuous VCP feature."""
        last_error = None
        with self.lock:
            for _attempt in range(RETRIES):
                try:
                    self._write_ddc([0x01, code])
                    time.sleep(DELAY_BEFORE_READ)
                    reply = os.read(self.fd, 11)
                except OSError as e:
                    last_error = e
                    time.sleep(DELAY_AFTER_WRITE)
                    continue
                time.sleep(DELAY_AFTER_WRITE)
                if len(reply) < 11 or reply[2] != 0x02 or reply[4] != code:
                    last_error = DDCError("unexpected reply %s" % reply.hex())
                    continue
                if reply[10] != self._checksum(0x50, reply[:10]):
                    last_error = DDCError("bad checksum %s" % reply.hex())
                    continue
                if reply[3] != 0:
                    raise DDCError("VCP 0x%02x not supported" % code)
                maximum = (reply[6] << 8) | reply[7]
                current = (reply[8] << 8) | reply[9]
                return current, maximum
        raise DDCError("bus %d: %s" % (self.number, last_error))

    def set_vcp(self, code, value):
        last_error = None
        with self.lock:
            for _attempt in range(RETRIES):
                try:
                    self._write_ddc([0x03, code, (value >> 8) & 0xFF, value & 0xFF])
                    time.sleep(DELAY_AFTER_WRITE)
                    return
                except OSError as e:
                    last_error = e
                    time.sleep(DELAY_AFTER_WRITE)
        raise DDCError("bus %d: %s" % (self.number, last_error))


class DDCMonitor:
    """A DDC/CI capable monitor with known brightness range."""

    def __init__(self, bus, maximum, current):
        self.bus = bus
        self.maximum = max(1, maximum)
        self.initial_percent = round(current * 100 / self.maximum)

    def percent_to_raw(self, percent):
        return max(0, min(self.maximum, round(percent * self.maximum / 100)))


def discover(edids):
    """Find a DDC/CI capable bus for each EDID.

    edids: list of (key, base_edid) - identical EDIDs may appear more than once
    (same model without serial number); they are matched in bus order.
    Returns {key: DDCMonitor}.
    """
    wanted = {}
    for key, block in edids:
        if block:
            wanted.setdefault(block, []).append(key)

    found = {}
    for number in candidate_buses():
        try:
            bus = Bus(number)
        except OSError:
            continue
        block = bus.read_edid()
        keys = wanted.get(block) if block else None
        if not keys:
            bus.close()
            continue
        try:
            current, maximum = bus.get_vcp(VCP_BRIGHTNESS)
        except (DDCError, OSError) as e:
            log.info("i2c-%d: monitor found but no DDC/CI brightness (%s)", number, e)
            bus.close()
            continue
        key = keys.pop(0)
        log.info("%s: DDC/CI on i2c-%d (brightness %d/%d)", key, number, current, maximum)
        found[key] = DDCMonitor(bus, maximum, current)
    return found


class DDCWorker:
    """Applies brightness changes in a background thread.

    Only the newest value per monitor is written, so fast slider movements or
    fades never queue up slow i2c transfers.
    """

    def __init__(self):
        self._pending = {}
        self._busy = False
        self._cond = threading.Condition()
        self._thread = threading.Thread(target=self._run, name="ddc-worker", daemon=True)
        self._thread.start()

    def set_percent(self, monitor, percent):
        with self._cond:
            self._pending[monitor] = percent
            self._cond.notify_all()

    def flush(self, timeout):
        """Wait until all queued values are written (used on shutdown)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while (self._pending or self._busy) and time.monotonic() < deadline:
                self._cond.wait(0.05)

    def _run(self):
        last = {}
        while True:
            with self._cond:
                self._busy = False
                self._cond.notify_all()
                while not self._pending:
                    self._cond.wait()
                jobs = self._pending
                self._pending = {}
                self._busy = True
            for monitor, percent in jobs.items():
                raw = monitor.percent_to_raw(percent)
                if last.get(monitor) == raw:
                    continue
                try:
                    monitor.bus.set_vcp(VCP_BRIGHTNESS, raw)
                    last[monitor] = raw
                except (DDCError, OSError) as e:
                    log.warning("Setting brightness failed: %s", e)
