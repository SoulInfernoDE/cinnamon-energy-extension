"""DDC/CI access to external monitors over /dev/i2c-*.

Changing the brightness through DDC/CI changes the monitor's backlight, which
actually lowers its power draw (unlike software gamma dimming).
"""

import errno
import fcntl
import glob
import logging
import os
import re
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
# Wait this long after the last write before reading back (a fade keeps writing)
VERIFY_DELAY = 0.3
# How often a value that did not arrive is written again before giving up
REWRITES = 2

# Results reported by the worker
ANSWERED = "answered"
SILENT = "silent"
IGNORED = "ignored"     # answers, but did not carry out the last change
UNPROVEN = "unproven"   # ignored a change before, and the value now wanted cannot tell

# Value for "force": write only if the last write is not known to have arrived
IF_UNCONFIRMED = "if-unconfirmed"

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
        # A closed bus must never write to a recycled file descriptor
        fd, self.fd = self.fd, -1
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    def _address(self, addr):
        if self.fd < 0:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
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

    def get_vcp(self, code, retries=RETRIES):
        """Return (current, maximum) of a continuous VCP feature."""
        last_error = None
        with self.lock:
            for _attempt in range(retries):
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

    def set_vcp(self, code, value, retries=RETRIES):
        last_error = None
        with self.lock:
            for _attempt in range(retries):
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

    def __init__(self, bus, maximum, current, edid=None):
        self.bus = bus
        self.edid = edid
        self.current = current  # raw value read last (worker thread only)
        # Main thread only:
        self.failed = False     # does not answer at the moment
        self.ignoring = False   # did not carry out the last change
        self.unproven = False   # ignored a change before, unknown whether it still does
        self.answered_at = time.monotonic()     # None: not since it was last doubtful
        self.retry_source = None
        self.retry_count = 0
        self.rest_percent = None    # level to leave behind when software takes over
        self.maximum = max(1, maximum)
        self.initial_percent = round(current * 100 / self.maximum)

    def percent_to_raw(self, percent):
        return max(0, min(self.maximum, round(percent * self.maximum / 100)))


def natural_key(name):
    """Sort key that puts DisplayPort-8 before DisplayPort-10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def discover(wanted, connected=(), skip_buses=(), between=None):
    """Find the DDC/CI bus of each monitor.

    wanted: list of (key, base_edid).
    connected: the same for all connected outputs, also disabled ones. They are
    needed to tell identical monitors apart.
    skip_buses: bus numbers that already belong to another monitor.
    between: called between transfers so a long scan can be interleaved.
    Returns ({key: DDCMonitor}, set of keys that cannot be told apart).
    """
    between = between or (lambda: None)
    wanted_keys = {key for key, block in wanted if block}
    groups = {}
    for key, block in wanted:
        if block:
            groups.setdefault(block, set()).add(key)
    for key, block in connected:
        if block in groups:
            groups[block].add(key)

    buses = {}
    for number in candidate_buses():
        if number in skip_buses:
            continue
        between()
        try:
            bus = Bus(number)
        except OSError:
            continue
        block = bus.read_edid()
        if block in groups:
            buses.setdefault(block, []).append(bus)
        else:
            bus.close()

    found, ambiguous = {}, set()
    for block, keys in groups.items():
        # Identical monitors are told apart by bus order. None stands for a bus
        # whose monitor does not answer, so a silent one keeps its place.
        keys = sorted(keys, key=natural_key)
        monitors = [_open_monitor(bus, block, between) for bus in buses.get(block, [])]
        answering = [m for m in monitors if m]
        if len(keys) == 1:
            matched = answering
        elif len(monitors) == len(keys):
            matched = monitors
        elif len(answering) == len(keys):
            matched = answering
        else:
            # Better software control than moving the brightness of the wrong monitor
            matched = []
            if answering:
                ambiguous.update(wanted_keys.intersection(keys))
        for key, monitor in zip(keys, matched):
            if monitor and key in wanted_keys:
                found[key] = monitor
        for monitor in answering:
            if monitor not in found.values():
                monitor.bus.close()
    return found, ambiguous


def _open_monitor(bus, block, between):
    between()
    try:
        current, maximum = bus.get_vcp(VCP_BRIGHTNESS)
    except (DDCError, OSError) as e:
        log.debug("i2c-%d: monitor found but no DDC/CI brightness (%s)", bus.number, e)
        bus.close()
        return None
    return DDCMonitor(bus, maximum, current, block)


class Stopped(Exception):
    """Raised inside worker jobs when the worker is shutting down."""


class DDCWorker:
    """Does all DDC/CI transfers in one background thread.

    Only the newest value per monitor is written, so fast slider movements or
    fades never queue up slow i2c transfers, and writes go before everything
    else. on_result(monitor, result) is called in the worker thread. Only a
    valid reply counts as an answer, because some monitors acknowledge writes
    on the bus while DDC/CI is switched off or while they are waking up. Every
    write is therefore read back, repeated if the value did not arrive, and
    reported as IGNORED if the monitor does not carry it out.
    """

    def __init__(self, on_result=None):
        self._on_result = on_result or (lambda monitor, result: None)
        self._pending = {}      # monitor -> (percent, force)
        self._probes = []
        self._calls = []
        self._writing = False
        self._stopped = False
        self._cond = threading.Condition()
        # Worker thread only:
        self._last = {}
        self._silent = set()    # did not answer the last time
        self._slow = set()      # failed at least one attempt since the last answer
        self._ignoring = {}     # monitor -> value it kept instead of carrying out a change
        self._attempted = {}    # monitor -> last raw value sent, successful or not
        self._verify = {}       # monitor -> (time of the write, value before, rewrites so far)
        self._thread = threading.Thread(target=self._run, name="ddc-worker", daemon=True)
        self._thread.start()

    def set_percent(self, monitor, percent, force=False):
        """Write a brightness. force (True or IF_UNCONFIRMED) writes even if the value seems unchanged."""
        with self._cond:
            pending = self._pending.get(monitor, (0, False))[1]
            force = True if pending is True else force or pending
            self._pending[monitor] = (percent, force)
            self._cond.notify_all()

    def probe(self, monitor):
        """Check that the monitor still answers."""
        with self._cond:
            if monitor not in self._probes:
                self._probes.append(monitor)
            self._cond.notify_all()

    def recover(self, monitor, skip_buses=None):
        """Try to get a silent monitor back, or to make one carry out its value.

        If the bus is gone, it is opened again. skip_buses: buses of other
        monitors, or None to never change the bus number (identical monitors
        cannot be told apart by their EDID).
        """
        def job():
            if monitor in self._ignoring:
                self._write(monitor, None, True)
            elif not self._probe(monitor, attempts=2, report=False):
                self._reopen(monitor, skip_buses)
                self._probe(monitor, attempts=1)

        self.submit(job)

    def submit(self, function):
        """Run function() in the worker thread. Long jobs call checkpoint() now and then."""
        with self._cond:
            self._calls.append(function)
            self._cond.notify_all()

    def checkpoint(self):
        """Let waiting brightness changes through, for use inside worker jobs."""
        self._write_pending()
        if self._stopped:
            raise Stopped

    def retire(self, monitor):
        """Forget a monitor that is gone and close its bus."""
        with self._cond:
            self._pending.pop(monitor, None)
            if monitor in self._probes:
                self._probes.remove(monitor)

        def close():
            for known in (self._last, self._attempted, self._verify, self._ignoring):
                known.pop(monitor, None)
            for known in (self._silent, self._slow):
                known.discard(monitor)
            monitor.bus.close()

        self.submit(close)

    def stop(self, timeout):
        """Drop all work except writes and wait for those (used on shutdown)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            self._stopped = True
            self._probes = []
            self._calls = []
            self._cond.notify_all()
            while (self._pending or self._writing) and time.monotonic() < deadline:
                self._cond.wait(0.05)

    def _run(self):
        while True:
            with self._cond:
                while not (self._pending or self._probes or self._calls):
                    if not self._verify or self._stopped:
                        self._cond.wait()
                        continue
                    remaining = min(v[0] for v in self._verify.values()) + VERIFY_DELAY - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)
            try:
                self._write_pending()
                with self._cond:
                    probe = self._probes.pop(0) if self._probes else None
                    call = self._calls.pop(0) if self._calls and not probe else None
                if probe:
                    self._probe(probe)
                elif call:
                    call()
                else:
                    now = time.monotonic()
                    due = [m for m, v in self._verify.items() if now - v[0] >= VERIFY_DELAY]
                    if due:
                        self._probe(due[0])
            except Stopped:
                pass
            except Exception:
                log.exception("DDC/CI job failed")

    def _write_pending(self):
        while True:
            with self._cond:
                if not self._pending:
                    self._writing = False
                    self._cond.notify_all()
                    return
                # Failing transfers cost the most time and must not delay the other monitors
                monitor = min(self._pending, key=lambda m: m in self._slow)
                percent, force = self._pending.pop(monitor)
                self._writing = True
            try:
                self._write(monitor, percent, force)
            except Exception:
                log.exception("Writing the brightness failed")

    def _write(self, monitor, percent, force):
        """Write a brightness; percent None repeats the last one."""
        if force == IF_UNCONFIRMED:
            refused = monitor in self._ignoring and not self._near(
                monitor, self._attempted[monitor], self._ignoring[monitor])
            force = refused or monitor in self._silent or monitor in self._verify
        raw = self._attempted.get(monitor) if percent is None else monitor.percent_to_raw(percent)
        if raw is None or not force and self._last.get(monitor) == raw:
            return
        silent = monitor in self._silent
        if silent and not force and self._attempted.get(monitor) == raw:
            return  # tried already; the retries take care of it
        self._attempted[monitor] = raw
        try:
            monitor.bus.set_vcp(VCP_BRIGHTNESS, raw, 1 if silent else RETRIES)
        except (DDCError, OSError) as e:
            self._slow.add(monitor)
            self._report(monitor, SILENT, e)
        else:
            self._last[monitor] = raw
            # During a fade the value before the first unverified write counts
            before = self._verify[monitor][1] if monitor in self._verify else monitor.current
            self._verify[monitor] = (time.monotonic(), before, 0)

    def _probe(self, monitor, attempts=None, report=True):
        if attempts is None:
            attempts = 2 if monitor in self._silent else 2 * RETRIES
        error = None
        for attempt in range(attempts):
            if attempt:
                self.checkpoint()
            try:
                current, _maximum = monitor.bus.get_vcp(VCP_BRIGHTNESS, retries=1)
            except (DDCError, OSError) as e:
                error = e
                self._slow.add(monitor)
            else:
                self._slow.discard(monitor)
                self._evaluate(monitor, current)
                return True
        if report:
            self._report(monitor, SILENT, error)
        return False

    @staticmethod
    def _near(monitor, a, b):
        return abs(a - b) <= max(2, monitor.maximum * 3 // 100)

    def _evaluate(self, monitor, current):
        """The monitor answered with its current value."""
        def near(a, b):
            return self._near(monitor, a, b)

        if monitor in self._silent:
            # Whatever was sent meanwhile may have been ignored: the report makes it written again
            monitor.current = current
            self._last.pop(monitor, None)
            self._report(monitor, ANSWERED)
            return
        if monitor in self._ignoring:
            # Only movement caused by a write proves that the monitor follows again. Being
            # near the target does not: it may simply have returned to the kept value.
            kept, raw = self._ignoring[monitor], self._attempted[monitor]
            if monitor in self._verify:
                if near(current, kept) and near(raw, kept):
                    self._report(monitor, UNPROVEN)
                    return
            elif near(current, kept):
                self._report(monitor, UNPROVEN if near(raw, kept) else IGNORED)
                return
            else:
                # Changed with the buttons of the monitor or by another picture mode
                self._ignoring[monitor] = monitor.current = current
                if near(raw, kept) or near(raw, current):
                    # Nothing was left to carry out, so the new value stays
                    self._last[monitor] = raw
                    self._attempted[monitor] = current
                    self._report(monitor, UNPROVEN)
                else:
                    self._write(monitor, None, True)
                return
        if monitor in self._verify:
            raw = self._attempted[monitor]
            written, before, rewrites = self._verify[monitor]
            if not near(current, raw):
                if time.monotonic() - written < VERIFY_DELAY:
                    return  # the monitor needs a moment, it is read again soon
                if rewrites < REWRITES:
                    self._write(monitor, None, True)
                    if monitor in self._verify:
                        self._verify[monitor] = (time.monotonic(), before, rewrites + 1)
                    return
                # Monitors with coarse brightness steps arrive nearby and do not follow small changes
                moved = abs(current - raw) < abs(before - raw) and not near(current, before)
                if not moved and (monitor in self._ignoring or abs(raw - before) > monitor.maximum // 10):
                    monitor.current = current
                    self._last.pop(monitor, None)
                    self._report(monitor, IGNORED)
                    return
        monitor.current = current
        self._report(monitor, ANSWERED)

    def _report(self, monitor, result, error=None):
        self._verify.pop(monitor, None)
        self._silent.discard(monitor)
        if result in (IGNORED, UNPROVEN):
            self._ignoring.setdefault(monitor, monitor.current)
        else:
            self._ignoring.pop(monitor, None)
        if result == SILENT:
            self._silent.add(monitor)
            log.debug("i2c-%d does not answer: %s", monitor.bus.number, error)
            self._last.pop(monitor, None)
        self._on_result(monitor, result)

    def _reopen(self, monitor, skip_buses):
        """Hotplugging can recreate the i2c adapter, also under another number."""
        number = monitor.bus.number
        for _attempt in range(RETRIES):
            self.checkpoint()
            try:
                bus = Bus(number)
            except OSError as e:
                if e.errno in (errno.ENOENT, errno.ENXIO, errno.ENODEV):
                    break
                return
            block = bus.read_edid()
            if block == monitor.edid:
                self._replace_bus(monitor, bus)
                return
            bus.close()
            if block:
                break
        else:
            return  # unreadable right now, but nothing says that the bus has changed

        if skip_buses is None:
            return
        matching = []
        for other in candidate_buses():
            if other == number or other in skip_buses:
                continue
            self.checkpoint()
            try:
                bus = Bus(other)
            except OSError:
                continue
            if bus.read_edid() == monitor.edid:
                matching.append(bus)
            else:
                bus.close()
        if len(matching) == 1:
            self._replace_bus(monitor, matching[0])
        else:
            for bus in matching:
                bus.close()

    @staticmethod
    def _replace_bus(monitor, bus):
        old, monitor.bus = monitor.bus, bus
        old.close()
