"""Session daemon: applies monitor brightness and dims after mouse inactivity."""

import argparse
import logging
import os
import signal
import sys
import time

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

from . import config, ddc
from .x11 import GammaControl, X11Session

log = logging.getLogger("cinnamon-energy")

# After a real input event the raw event selection is paused for this long:
# while the mouse is moving we only need to know "there was activity this
# second", not every single motion event (1000 Hz mice would waste CPU).
RELISTEN_DELAY_MS = 1000
FADE_DURATION = 2.0
FADE_STEP_MS = 50
INHIBIT_RECHECK_S = 30
GAMMA_REFRESH_S = 10
IDLE_INHIBIT_FLAG = 8
# Seconds until a monitor that stopped answering is asked again (last value repeats)
DDC_RETRY_DELAYS_S = (2, 5, 10, 30)
# Monitors that were just switched on may need a moment before they answer
DDC_REPROBE_DELAYS_S = (5, 30)


INTERNAL_PANEL_PREFIXES = ("eDP", "LVDS", "DSI")


def is_backlight_panel(output_name):
    """Built-in laptop panels are handled by cinnamon-settings-daemon's backlight control."""
    return output_name.startswith(INTERNAL_PANEL_PREFIXES) and bool(os.listdir("/sys/class/backlight"))


class MonitorState:
    def __init__(self, output, ddc_monitor, method, reason):
        self.output = output
        self.ddc = ddc_monitor
        self.method = method
        self._reason = reason

    @property
    def name(self):
        return self.output.name

    @property
    def failed(self):
        return self.method == config.METHOD_DDC and self.ddc.failed

    @property
    def state(self):
        """How the monitor is controlled right now."""
        return self.live()[0]

    @property
    def reason(self):
        return self.live()[1]

    def live(self):
        """Return (state, reason). Hardware control is only claimed if it was confirmed recently."""
        if self.method != config.METHOD_DDC:
            return self.method, self._reason
        if self.ddc.failed:
            return config.STATE_ERROR, config.REASON_NOT_RESPONDING
        if self.ddc.ignoring:
            return config.STATE_IGNORED, config.REASON_IGNORED
        if self.ddc.unproven:
            return config.STATE_UNKNOWN, config.REASON_UNPROVEN
        if self.ddc.answered_at is None or time.monotonic() - self.ddc.answered_at > config.FRESH_S:
            return config.STATE_UNKNOWN, config.REASON_CHECKING
        return config.METHOD_DDC, config.REASON_NONE


class Daemon:
    def __init__(self, loop):
        self.loop = loop
        self.settings = Gio.Settings.new(config.SCHEMA_ID)
        self.session = X11Session(self.on_activity, self.on_outputs_changed, loop.quit)
        self.gamma = GammaControl(self.session)
        self.ddc_worker = ddc.DDCWorker(
            lambda monitor, result: GLib.idle_add(self.on_ddc_result, monitor, result))

        self.monitors = []
        self.scanned = False
        self.reported = None    # states as the clients know them
        self.connected = []     # (name, EDID) of all connected outputs, also disabled ones
        # (output name, EDID) -> DDCMonitor, or None if probed without an answer
        self.ddc_cache = {}
        self.scan_generation = 0
        # Monitors that have been hardware-controlled; never given up on
        self.known_hardware = set()
        self.ambiguous = set()
        self.reprobe_source = None
        self.reprobe_count = 0

        self.dim_progress = 0.0     # 0 = normal brightness, 1 = fully dimmed
        self.dim_target = 0.0
        self.last_activity = time.monotonic()
        self.idle_source = None
        self.relisten_source = None
        self.fade_source = None

        self.dbus_connection = None
        self.dbus_reg_id = None

        self.settings.connect("changed", self.on_settings_changed)
        GLib.timeout_add_seconds(GAMMA_REFRESH_S, self.refresh_gamma)

        self.rescan()
        self.update_idle_watch()

    # ---- D-Bus -----------------------------------------------------------

    def own_name(self):
        Gio.bus_own_name(Gio.BusType.SESSION, config.DBUS_NAME, Gio.BusNameOwnerFlags.NONE,
                         self.on_bus_acquired, None, self.on_name_lost)

    def on_bus_acquired(self, connection, _name):
        self.dbus_connection = connection
        node = Gio.DBusNodeInfo.new_for_xml(config.DBUS_XML)
        self.dbus_reg_id = connection.register_object(config.DBUS_PATH, node.interfaces[0],
                                                      self.on_dbus_call, None, None)

    def on_name_lost(self, _connection, _name):
        log.error("Another instance is already running")
        self.loop.quit()

    def on_dbus_call(self, _conn, _sender, _path, _iface, method, _params, invocation):
        if method == "GetMonitors":
            monitors = [(m.name, m.output.display_name,
                         config.METHOD_NONE if m.failed else m.method, self.base_percent(m)) for m in self.monitors]
            invocation.return_value(GLib.Variant("(a(sssi))", (monitors,)))
        elif method == "GetMonitorDetails" and not self.scanned:
            invocation.return_dbus_error(config.DBUS_ERROR_DETECTING, "Monitor detection is running")
        elif method == "GetMonitorDetails":
            self.reported = self.live_states()
            details = [{
                "name": GLib.Variant("s", m.name),
                "display-name": GLib.Variant("s", m.output.display_name),
                "state": GLib.Variant("s", m.state),
                "reason": GLib.Variant("s", m.reason),
                "brightness": GLib.Variant("i", self.base_percent(m)),
            } for m in self.monitors]
            invocation.return_value(GLib.Variant("(aa{sv})", (details,)))
        elif method == "Check":
            self.check_ddc()
            invocation.return_value(None)
        elif method == "GetDimmed":
            invocation.return_value(GLib.Variant("(b)", (self.dim_target > 0,)))
        elif method == "Rescan":
            self.reprobe_count = 0
            self.rescan(redetect=True)
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def emit(self, signal_name, params=None):
        if self.dbus_connection:
            self.dbus_connection.emit_signal(None, config.DBUS_PATH, config.DBUS_IFACE, signal_name, params)

    # ---- monitor discovery -----------------------------------------------

    def on_outputs_changed(self):
        self.reprobe_count = 0
        self.rescan(ask_silent=True)

    def rescan(self, ask_silent=False, redetect=False, timed=False):
        """Update the list of monitors.

        ask_silent: also ask monitors again that did not answer before.
        timed: only a repetition; leave everything alone unless something new is found.
        redetect: forget everything known and detect all monitors from scratch.
        """
        everything = self.session.outputs()
        self.connected = [(o.name, o.edid) for o in everything]
        outputs = [o for o in everything if o.crtc and not is_backlight_panel(o.name)]
        self.scan_generation += 1
        generation = self.scan_generation
        self._remove_source("reprobe_source")

        present = {(o.name, o.edid) for o in outputs}
        for key in list(self.ddc_cache):
            if key not in present:
                self.drop_hardware(key)

        def is_wanted(key):
            if redetect or key not in self.ddc_cache:
                return True
            monitor = self.ddc_cache[key]
            return ask_silent and (monitor is None or monitor.failed)

        # Identical monitors are told apart by bus order, so they are only detected together
        edids = {o.edid for o in outputs if o.edid and is_wanted((o.name, o.edid))}
        wanted = [(o.name, o.edid) for o in outputs if o.edid in edids]
        if self.settings.get_string("control-method") == "gamma" or not wanted or not ddc.accessible():
            # Nothing was probed, so nothing is remembered as "does not answer"
            self.finish_scan(generation, outputs, [], {}, set(), False, timed)
            return

        in_use = {m.bus.number for key, m in self.ddc_cache.items() if m and key not in wanted}
        connected = list(self.connected)

        def job():
            try:
                found, ambiguous = ddc.discover(wanted, connected, in_use, self.ddc_worker.checkpoint)
            except ddc.Stopped:
                return
            except Exception:
                log.exception("DDC/CI discovery failed")
                found, ambiguous = {}, set()
            GLib.idle_add(self.finish_scan, generation, outputs, wanted, found, ambiguous, redetect, timed)

        self.ddc_worker.submit(job)

    def drop_hardware(self, key):
        monitor = self.ddc_cache.pop(key)
        if monitor:
            self.cancel_retry(monitor)
            self.ddc_worker.retire(monitor)

    def choose_method(self, output):
        """Return (method, reason) for an output."""
        setting = self.settings.get_string("control-method")
        key = (output.name, output.edid)
        if setting == "gamma":
            reason = config.REASON_FORCED
        elif self.ddc_cache.get(key):
            return config.METHOD_DDC, config.REASON_NONE
        elif not output.edid:
            reason = config.REASON_NO_EDID
        elif key in self.ambiguous:
            reason = config.REASON_AMBIGUOUS
        elif key in self.ddc_cache:
            reason = config.REASON_NO_ANSWER
        else:
            reason = config.REASON_NO_ACCESS
        if setting == "ddc":
            return config.METHOD_NONE, reason
        if not self.gamma.supported(output.crtc):
            return config.METHOD_NONE, config.REASON_NO_GAMMA
        return config.METHOD_GAMMA, reason

    def finish_scan(self, generation, outputs, probed, found, ambiguous, redetect, timed):
        if generation != self.scan_generation:
            # A newer scan is running and will find these monitors itself
            for monitor in found.values():
                self.ddc_worker.retire(monitor)
            return False
        fresh = []
        changed = False
        for key in probed:
            monitor = found.get(key[0])
            known = self.ddc_cache.get(key)
            if monitor and known and not redetect and not known.failed and \
                    known.bus.number == monitor.bus.number:
                # Asked only together with an identical monitor
                self.ddc_worker.retire(monitor)
                monitor = known
            elif monitor or not known or redetect:
                changed = changed or bool(monitor or known) or key not in self.ddc_cache
                if known:
                    self.drop_hardware(key)
                self.ddc_cache[key] = monitor
                if monitor:
                    fresh.append(monitor)
                    log.info("%s: DDC/CI on i2c-%d", key[0], monitor.bus.number)
            # else: a known monitor that is silent right now stays hardware-controlled and is retried
            if monitor:
                self.known_hardware.add(key)
            is_ambiguous = key[0] in ambiguous and not self.ddc_cache[key]
            if is_ambiguous != (key in self.ambiguous):
                changed = True
                self.ambiguous.symmetric_difference_update({key})
        if timed and not changed:
            self.schedule_reprobe()
            return False

        chosen = [(o, *self.choose_method(o)) for o in outputs]
        hardware_crtcs = {o.crtc for o, method, _reason in chosen if method == config.METHOD_DDC}
        monitors = []
        for o, method, reason in chosen:
            if method == config.METHOD_GAMMA and o.crtc in hardware_crtcs:
                # The ramp would also darken the hardware-controlled monitor showing the same picture
                method, reason = config.METHOD_NONE, config.REASON_MIRRORED
            monitors.append(MonitorState(o, self.ddc_cache.get((o.name, o.edid)), method, reason))
            log.info("%s (%s): %s %s", o.name, o.display_name, method, reason)

        # Release gamma ramps that are no longer ours
        gamma_crtcs = {m.output.crtc for m in monitors if m.method == config.METHOD_GAMMA}
        for crtc in list(self.gamma.base):
            if crtc not in gamma_crtcs:
                self.gamma.restore(crtc)
                del self.gamma.base[crtc]

        # Do not leave a backlight dimmed when software control takes over
        had_hardware = {m.name for m in self.monitors if m.method == config.METHOD_DDC}
        for m in monitors:
            if m.method == config.METHOD_DDC:
                m.ddc.rest_percent = None
                if m.name not in had_hardware and m.ddc not in fresh:
                    fresh.append(m.ddc)
                    m.ddc.answered_at = None
            elif m.ddc and m.name in had_hardware:
                m.ddc.rest_percent = self.base_percent(m)
                self.ddc_worker.set_percent(m.ddc, m.ddc.rest_percent, force=True)

        self.monitors = monitors
        self.seed_brightness()
        # Values are only forced onto new monitors; on the others that would
        # overwrite what was set with the buttons of the monitor.
        self.apply(force=fresh)
        for m in monitors:
            if m.method == config.METHOD_DDC and not timed:
                if m.ddc not in fresh:
                    m.ddc.answered_at = None
                self.ddc_worker.probe(m.ddc)
        self.scanned = True
        self.emit("MonitorsChanged")
        self.schedule_reprobe()
        return False

    def schedule_reprobe(self):
        """Ask silent monitors again: they may be waking up, known ones may come back any time."""
        silent = {key for key, monitor in self.ddc_cache.items() if monitor is None}
        if not silent or self.settings.get_string("control-method") == "gamma":
            return
        if self.reprobe_count >= len(DDC_REPROBE_DELAYS_S) and not silent & self.known_hardware:
            return
        delay = DDC_REPROBE_DELAYS_S[min(self.reprobe_count, len(DDC_REPROBE_DELAYS_S) - 1)]
        self.reprobe_count += 1

        def fire():
            self.reprobe_source = None
            self.rescan(ask_silent=True, timed=True)
            return False

        self._remove_source("reprobe_source")
        self.reprobe_source = GLib.timeout_add_seconds(delay, fire)

    # ---- live hardware state ---------------------------------------------

    def check_ddc(self):
        for m in self.monitors:
            if m.method == config.METHOD_DDC:
                self.ddc_worker.probe(m.ddc)
                if m.ddc.ignoring:
                    # Somebody is looking at the page and may just have unlocked the brightness
                    self.schedule_retry(m.ddc)

    def live_states(self):
        return [(m.name, *m.live()) for m in self.monitors]

    def on_ddc_result(self, monitor, result):
        """The service found out how a monitor responds."""
        if monitor not in self.ddc_cache.values():
            return False
        before = monitor.failed, monitor.ignoring, monitor.unproven
        monitor.failed = result == ddc.SILENT
        monitor.ignoring = result == ddc.IGNORED
        monitor.unproven = result == ddc.UNPROVEN
        if result != ddc.SILENT:
            monitor.answered_at = time.monotonic()
        if before != (monitor.failed, monitor.ignoring, monitor.unproven):
            log.log(logging.INFO if result == ddc.ANSWERED else logging.WARNING, "i2c-%d: DDC/CI %s",
                    monitor.bus.number, {ddc.ANSWERED: "works again", ddc.SILENT: "does not answer",
                                         ddc.IGNORED: "ignored a brightness change",
                                         ddc.UNPROVEN: "may ignore brightness changes"}[result])
            self.cancel_retry(monitor)
            if result == ddc.ANSWERED:
                if monitor.rest_percent is not None:
                    self.ddc_worker.set_percent(monitor, monitor.rest_percent)
                self.apply()
        # A monitor may take a while to follow, but one that refuses is not pestered forever
        if result == ddc.SILENT or result == ddc.IGNORED and monitor.retry_count < len(DDC_RETRY_DELAYS_S):
            self.schedule_retry(monitor)
        states = self.live_states()
        if states != self.reported:
            self.reported = states
            self.emit("MonitorStatesChanged")
        return False

    def schedule_retry(self, monitor):
        if monitor.retry_source:
            return
        delay = DDC_RETRY_DELAYS_S[min(monitor.retry_count, len(DDC_RETRY_DELAYS_S) - 1)]
        monitor.retry_count += 1

        def fire():
            monitor.retry_source = None
            unique = sum(1 for _name, edid in self.connected if edid == monitor.edid) <= 1
            others = {m.bus.number for m in self.ddc_cache.values() if m and m is not monitor}
            self.ddc_worker.recover(monitor, others if unique else None)
            if not unique and monitor.failed and monitor.retry_count > 2:
                # Identical monitors can only be found again together
                self.rescan(ask_silent=True, timed=True)
            return False

        monitor.retry_source = GLib.timeout_add_seconds(delay, fire)

    def cancel_retry(self, monitor):
        monitor.retry_count = 0
        if monitor.retry_source:
            GLib.source_remove(monitor.retry_source)
            monitor.retry_source = None

    def hurry_retries(self):
        """The brightness matters right now, so do not wait for a long retry delay."""
        for monitor in self.ddc_cache.values():
            if monitor and (monitor.failed or monitor.ignoring):
                self.cancel_retry(monitor)
                self.schedule_retry(monitor)

    def seed_brightness(self):
        """Store the current hardware brightness of new monitors so nothing jumps."""
        values = dict(self.settings.get_value("monitor-brightness").unpack())
        changed = False
        for m in self.monitors:
            # Software monitors start at 100 % anyway. Storing that would make the
            # backlight jump if hardware control becomes available later.
            if m.method == config.METHOD_DDC and m.name not in values:
                values[m.name] = m.ddc.initial_percent
                changed = True
        if changed:
            self.settings.set_value("monitor-brightness", GLib.Variant("a{si}", values))

    # ---- brightness ------------------------------------------------------

    def base_percent(self, monitor):
        if self.settings.get_string("brightness-mode") == "all":
            return self.settings.get_int("brightness-all")
        values = self.settings.get_value("monitor-brightness").unpack()
        return values.get(monitor.name, 100)

    def effective_percent(self, monitor):
        base = self.base_percent(monitor)
        if self.dim_progress > 0 and monitor.name not in self.settings.get_strv("idle-dim-excluded"):
            intensity = self.settings.get_int("idle-dim-intensity")
            dimmed = base * (100 - intensity) / 100.0
            base = base + (dimmed - base) * self.dim_progress
        return base

    def apply(self, only_gamma=False, fading=False, force=()):
        for m in self.monitors:
            value = self.effective_percent(m)
            if m.method == config.METHOD_DDC:
                # Trying a silent monitor is worthwhile, but not for every step of a fade
                if not only_gamma and not (fading and m.failed):
                    self.ddc_worker.set_percent(m.ddc, value, m.ddc in force)
            elif m.method == config.METHOD_GAMMA:
                self.gamma.set_percent(m.output.crtc, max(config.GAMMA_MIN_PERCENT, value))

    def refresh_gamma(self):
        # Night light or colour management may have replaced our ramp
        if any(m.method == config.METHOD_GAMMA and self.gamma.drifted(m.output.crtc) for m in self.monitors):
            self.apply(only_gamma=True)
        return True

    def on_settings_changed(self, _settings, key):
        if key == "control-method":
            self.reprobe_count = 0
            self.rescan()
        elif key in ("brightness-mode", "brightness-all", "monitor-brightness",
                     "idle-dim-intensity", "idle-dim-excluded"):
            self.apply()
            self.hurry_retries()
        elif key.startswith("idle-dim"):
            self.update_idle_watch()

    # ---- idle dimming ----------------------------------------------------

    def idle_enabled(self):
        return self.settings.get_boolean("idle-dim-enabled")

    def update_idle_watch(self):
        self._remove_source("idle_source")
        self._remove_source("relisten_source")
        if not self.idle_enabled():
            self.session.set_listening(False, False)
            self.set_dimmed(False)
            return
        self.session.set_listening(True, self.settings.get_boolean("idle-dim-keyboard"))
        self.last_activity = time.monotonic()
        self.schedule_idle_check(self.settings.get_int("idle-dim-time"))

    def schedule_idle_check(self, seconds):
        self._remove_source("idle_source")
        self.idle_source = GLib.timeout_add(int(max(1, seconds) * 1000), self.on_idle_check)

    def on_activity(self):
        self.last_activity = time.monotonic()
        if self.dim_target > 0:
            log.debug("Real input, restoring brightness")
            self.set_dimmed(False)
        if not self.idle_enabled():
            return
        self.session.set_listening(False, self.session.count_keyboard)
        self._remove_source("relisten_source")
        self.relisten_source = GLib.timeout_add(RELISTEN_DELAY_MS, self.on_relisten)
        self.schedule_idle_check(self.settings.get_int("idle-dim-time"))

    def on_relisten(self):
        self.relisten_source = None
        if self.idle_enabled():
            self.session.set_listening(True, self.settings.get_boolean("idle-dim-keyboard"))
        return False

    def on_idle_check(self):
        self.idle_source = None
        if not self.idle_enabled():
            return False
        timeout = self.settings.get_int("idle-dim-time")
        remaining = timeout - (time.monotonic() - self.last_activity)
        if remaining > 0.5:
            self.schedule_idle_check(remaining)
        elif self.settings.get_boolean("idle-dim-respect-inhibit") and self.idle_inhibited():
            log.debug("Dimming inhibited by an application")
            self.schedule_idle_check(INHIBIT_RECHECK_S)
        else:
            log.debug("No real mouse input for %d s, dimming", timeout)
            self.set_dimmed(True)
        return False

    def idle_inhibited(self):
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            result = bus.call_sync("org.gnome.SessionManager", "/org/gnome/SessionManager",
                                   "org.gnome.SessionManager", "IsInhibited",
                                   GLib.Variant("(u)", (IDLE_INHIBIT_FLAG,)), GLib.VariantType("(b)"),
                                   Gio.DBusCallFlags.NONE, 1000, None)
            return result.unpack()[0]
        except GLib.Error as e:
            log.debug("Inhibit check failed: %s", e.message)
            return False

    def set_dimmed(self, dimmed):
        target = 1.0 if dimmed else 0.0
        if target == self.dim_target and self.fade_source is None and self.dim_progress == target:
            return
        self.dim_target = target
        self.emit("DimmedChanged", GLib.Variant("(b)", (dimmed,)))
        self._remove_source("fade_source")
        if dimmed and self.settings.get_boolean("idle-dim-fade"):
            start = time.monotonic()
            begin = self.dim_progress

            def step():
                t = min(1.0, (time.monotonic() - start) / FADE_DURATION)
                self.dim_progress = begin + (1.0 - begin) * t
                self.apply(fading=t < 1.0)
                if t >= 1.0:
                    self.fade_source = None
                    return False
                return True

            self.fade_source = GLib.timeout_add(FADE_STEP_MS, step)
        else:
            # Waking up is always immediate
            self.dim_progress = target
            self.apply()
            self.hurry_retries()

    def _remove_source(self, attr):
        source = getattr(self, attr)
        if source:
            GLib.source_remove(source)
            setattr(self, attr, None)

    # ---- shutdown --------------------------------------------------------

    def shutdown(self):
        log.info("Shutting down, restoring brightness")
        self._remove_source("fade_source")
        self.dim_progress = 0.0
        try:
            self.gamma.restore_all()
            for m in self.monitors:
                if m.method == config.METHOD_DDC:
                    self.ddc_worker.set_percent(m.ddc, self.base_percent(m), ddc.IF_UNCONFIRMED)
                elif m.ddc and m.ddc.rest_percent is not None:
                    self.ddc_worker.set_percent(m.ddc, m.ddc.rest_percent, ddc.IF_UNCONFIRMED)
            self.ddc_worker.stop(4.0)
        except Exception:
            log.exception("Restoring brightness failed")


def main():
    parser = argparse.ArgumentParser(description="Monitor brightness and idle dimming for Cinnamon")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="cinnamon-energy: %(levelname)s %(message)s")

    if os.environ.get("XDG_SESSION_TYPE") == "wayland":
        log.error("Only X11 sessions are supported")
        return 1

    if Gio.SettingsSchemaSource.get_default().lookup(config.SCHEMA_ID, True) is None:
        log.error("GSettings schema %s is not installed", config.SCHEMA_ID)
        return 1

    loop = GLib.MainLoop()
    try:
        daemon = Daemon(loop)
    except Exception as e:
        log.error("Cannot start: %s", e)
        return 1
    daemon.own_name()

    def quit_loop(*_args):
        loop.quit()
        return False

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, quit_loop)

    loop.run()
    daemon.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
