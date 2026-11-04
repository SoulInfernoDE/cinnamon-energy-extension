"""Session daemon: applies monitor brightness and dims after mouse inactivity."""

import argparse
import logging
import os
import signal
import sys
import threading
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


INTERNAL_PANEL_PREFIXES = ("eDP", "LVDS", "DSI")


def is_backlight_panel(output_name):
    """Built-in laptop panels are handled by cinnamon-settings-daemon's backlight control."""
    return output_name.startswith(INTERNAL_PANEL_PREFIXES) and bool(os.listdir("/sys/class/backlight"))


class MonitorState:
    def __init__(self, output, ddc_monitor, method):
        self.output = output
        self.ddc = ddc_monitor
        self.method = method

    @property
    def name(self):
        return self.output.name


class Daemon:
    def __init__(self, loop):
        self.loop = loop
        self.settings = Gio.Settings.new(config.SCHEMA_ID)
        self.session = X11Session(self.on_activity, self.rescan)
        self.gamma = GammaControl(self.session)
        self.ddc_worker = ddc.DDCWorker()

        self.monitors = []
        self.ddc_cache = {}
        self.scan_generation = 0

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
            monitors = [(m.name, m.output.display_name, m.method, self.base_percent(m)) for m in self.monitors]
            invocation.return_value(GLib.Variant("(a(sssi))", (monitors,)))
        elif method == "GetDimmed":
            invocation.return_value(GLib.Variant("(b)", (self.dim_target > 0,)))
        elif method == "Rescan":
            self.ddc_cache = {}
            self.rescan()
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def emit(self, signal_name, params=None):
        if self.dbus_connection:
            self.dbus_connection.emit_signal(None, config.DBUS_PATH, config.DBUS_IFACE, signal_name, params)

    # ---- monitor discovery -----------------------------------------------

    def rescan(self):
        outputs = [o for o in self.session.outputs() if not is_backlight_panel(o.name)]
        self.scan_generation += 1
        generation = self.scan_generation
        method = self.settings.get_string("control-method")

        wanted = [(o.name, o.edid) for o in outputs if o.edid and (o.name, o.edid) not in self.ddc_cache]
        if method == "gamma" or not wanted or not ddc.accessible():
            self.finish_scan(generation, outputs, {})
            return

        def worker():
            try:
                found = ddc.discover(wanted)
            except Exception:
                log.exception("DDC/CI discovery failed")
                found = {}
            GLib.idle_add(self.finish_scan, generation, outputs, found)

        threading.Thread(target=worker, name="ddc-discover", daemon=True).start()

    def finish_scan(self, generation, outputs, found):
        if generation != self.scan_generation:
            return False
        for o in outputs:
            if o.edid and (o.name, o.edid) not in self.ddc_cache:
                self.ddc_cache[(o.name, o.edid)] = found.get(o.name)

        method = self.settings.get_string("control-method")
        monitors = []
        for o in outputs:
            ddc_monitor = self.ddc_cache.get((o.name, o.edid))
            if method == "gamma":
                chosen = config.METHOD_GAMMA
            elif ddc_monitor:
                chosen = config.METHOD_DDC
            elif method == "ddc":
                chosen = config.METHOD_NONE
            else:
                chosen = config.METHOD_GAMMA
            monitors.append(MonitorState(o, ddc_monitor, chosen))
            log.info("%s (%s): %s", o.name, o.display_name, chosen)

        # Release gamma ramps that are no longer ours
        gamma_crtcs = {m.output.crtc for m in monitors if m.method == config.METHOD_GAMMA}
        for crtc in list(self.gamma.base):
            if crtc not in gamma_crtcs:
                self.gamma.restore(crtc)
                del self.gamma.base[crtc]

        self.monitors = monitors
        self.seed_brightness()
        self.apply()
        self.emit("MonitorsChanged")
        return False

    def seed_brightness(self):
        """Store the current hardware brightness of new monitors so nothing jumps."""
        values = dict(self.settings.get_value("monitor-brightness").unpack())
        changed = False
        for m in self.monitors:
            if m.name not in values:
                values[m.name] = m.ddc.initial_percent if m.ddc else 100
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

    def apply(self, only_gamma=False):
        for m in self.monitors:
            value = self.effective_percent(m)
            if m.method == config.METHOD_DDC and not only_gamma:
                self.ddc_worker.set_percent(m.ddc, value)
            elif m.method == config.METHOD_GAMMA:
                self.gamma.set_percent(m.output.crtc, max(config.GAMMA_MIN_PERCENT, value))

    def refresh_gamma(self):
        # Night light or colour management may have replaced our ramp
        if any(m.method == config.METHOD_GAMMA and self.gamma.drifted(m.output.crtc) for m in self.monitors):
            self.apply(only_gamma=True)
        return True

    def on_settings_changed(self, _settings, key):
        if key == "control-method":
            self.rescan()
        elif key in ("brightness-mode", "brightness-all", "monitor-brightness",
                     "idle-dim-intensity", "idle-dim-excluded"):
            self.apply()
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
                self.apply()
                if t >= 1.0:
                    self.fade_source = None
                    return False
                return True

            self.fade_source = GLib.timeout_add(FADE_STEP_MS, step)
        else:
            # Waking up is always immediate
            self.dim_progress = target
            self.apply()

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
            for m in self.monitors:
                if m.method == config.METHOD_DDC:
                    self.ddc_worker.set_percent(m.ddc, self.base_percent(m))
            self.ddc_worker.flush(3.0)
            self.gamma.restore_all()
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
