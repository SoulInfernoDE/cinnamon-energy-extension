"""Brightness / dimming page for the Cinnamon "Power Management" settings module.

Built only from the widgets cinnamon-settings itself uses (xapp.GSettingsWidgets),
so it looks and behaves like the rest of System Settings.
"""

import os
import subprocess

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from xapp.GSettingsWidgets import (GSettingsComboBox, GSettingsSwitch, SettingsPage,
                                   SettingsStack, SettingsWidget, Switch)

from . import config
from .config import _

SCHEMA = config.SCHEMA_ID
DAEMON_PATH = os.environ.get("CINNAMON_ENERGY_DAEMON", "/usr/lib/cinnamon-energy-extension/cinnamon-energy-daemon")

DIM_DELAY_OPTIONS = [
    (30, _("30 seconds")),
    (60, _("1 minute")),
    (120, _("2 minutes")),
    (180, _("3 minutes")),
    (300, _("5 minutes")),
    (600, _("10 minutes")),
    (900, _("15 minutes")),
    (1200, _("20 minutes")),
    (1800, _("30 minutes")),
    (3600, _("1 hour")),
]

BRIGHTNESS_MODE_OPTIONS = [
    ("all", _("All monitors together")),
    ("individual", _("Each monitor separately")),
]

CONTROL_METHOD_OPTIONS = [
    ("auto", _("Automatic")),
    ("ddc", _("Monitor backlight only (DDC/CI)")),
    ("gamma", _("Software only (gamma)")),
]


# While the page is visible, ask the monitors this often whether they still answer
CHECK_INTERVAL_S = 10


# Page-side reasons for the state "unknown"
STATE_UNKNOWN = config.STATE_UNKNOWN
REASON_OUTDATED = "outdated"
REASON_NO_REPLY = "no-reply"


class State:
    """How a control state is presented. The text always says it, colour only adds to it."""

    def __init__(self, css_class, color, badge, explanation, hint=""):
        self.css_class = css_class
        self.color = color
        self.badge = badge
        self.explanation = explanation
        self.hint = hint


# Badge text is white on every badge colour (contrast of at least 4.5:1)
STATES = {
    config.METHOD_DDC: State("energy-hardware", "#2e7d32", _("Hardware (DDC/CI)"),
                             _("The monitor confirms the brightness. This normally changes its backlight "
                               "and saves energy."),
                             # Some monitors confirm every change, but HDR or a picture mode keeps the backlight
                             # as it is. That cannot be read back, so the user has to look.
                             _("If the picture does not get darker, HDR or the picture mode may lock the brightness "
                               "although the monitor confirms the change. Switch HDR off or choose another mode "
                               "in its on-screen menu, for example Energy Star.")),
    config.METHOD_GAMMA: State("energy-software", "#b35900", _("Software (gamma)"),
                               _("Only darkens the picture and saves no energy.")),
    config.STATE_ERROR: State("energy-error", "#c62828", _("Hardware not responding"),
                              _("The monitor cannot be adjusted at the moment.")),
    config.STATE_IGNORED: State("energy-ignored", "#c62828", _("Hardware ignored the change"),
                                _("The monitor answers, but did not carry out the last brightness change.")),
    config.METHOD_NONE: State("energy-none", "#616161", _("Not adjustable"),
                              _("The brightness cannot be changed with the selected control method.")),
    STATE_UNKNOWN: State("energy-unknown", "#616161", _("State unknown"),
                         _("It is not known how the monitor is controlled at the moment.")),
}

REASONS = {
    config.REASON_FORCED: _("Software control was selected as the control method."),
    config.REASON_NO_ACCESS: _("There is no access to the monitor connection (DDC/CI). "
                               "Log out and back in if the extension was just installed."),
    config.REASON_NO_EDID: _("The monitor does not identify itself, so DDC/CI cannot be used."),
    config.REASON_NO_ANSWER: _("The monitor does not answer over DDC/CI. Enable DDC/CI in its on-screen menu."),
    config.REASON_NOT_RESPONDING: _("The monitor no longer answers over DDC/CI. The service keeps trying."),
    config.REASON_IGNORED: _("Some picture modes (sRGB, HDR, dynamic contrast, eco) lock the brightness. "
                             "Change the mode in its on-screen menu."),
    config.REASON_UNPROVEN: _("The monitor ignored an earlier change. Move the slider to see whether it follows again."),
    config.REASON_CHECKING: _("The monitor is being asked."),
    config.REASON_NO_GAMMA: _("The graphics driver offers no software dimming for this connection."),
    config.REASON_AMBIGUOUS: _("Identical monitors cannot be told apart at the moment, so DDC/CI is not used."),
    config.REASON_MIRRORED: _("It shows the same picture as a monitor that is controlled through its hardware."),
    REASON_OUTDATED: _("An older version of the brightness service is still running. Log out and back in."),
    REASON_NO_REPLY: _("The brightness service does not reply."),
}


def state_info(state):
    return STATES.get(state, STATES[STATE_UNKNOWN])


def install_css():
    rules = [".energy-badge { color: #ffffff; text-shadow: none; border-radius: 4px; padding: 1px 8px; }"]
    for state in STATES.values():
        rules.append(".energy-badge.%s { background-color: %s; background-image: none; }" %
                     (state.css_class, state.color))
    provider = Gtk.CssProvider()
    provider.load_from_data("\n".join(rules).encode())
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider,
                                             Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


class StateBadge(Gtk.Label):
    """Coloured label that tells how a monitor is controlled right now."""

    def __init__(self):
        super().__init__()
        self.get_style_context().add_class("energy-badge")
        self.set_halign(Gtk.Align.CENTER)
        self.set_valign(Gtk.Align.CENTER)
        self.css_class = None

    def set_state(self, state):
        info = state_info(state)
        context = self.get_style_context()
        if self.css_class:
            context.remove_class(self.css_class)
        self.css_class = info.css_class
        context.add_class(self.css_class)
        self.set_text(info.badge)
        self.set_tooltip_text(info.explanation)


class ReasonLabel(Gtk.Label):
    """Small explanation why a monitor is not controlled through its hardware."""

    def __init__(self, xalign):
        super().__init__()
        self.set_line_wrap(True)
        self.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.set_max_width_chars(110)
        self.set_xalign(xalign)
        self.set_justify(Gtk.Justification.CENTER if xalign == 0.5 else Gtk.Justification.LEFT)
        self.set_no_show_all(True)
        self.get_style_context().add_class("dim-label")

    def set_reason(self, reason):
        text = REASONS.get(reason, "")
        self.set_markup("<small>%s</small>" % GLib.markup_escape_text(text))
        self.set_visible(bool(text))


class MonitorStateRow(SettingsWidget):
    """Monitor name with its state, used when there are no per-monitor sliders."""

    def __init__(self, title):
        super().__init__()
        self.badge = StateBadge()
        self.reason = ReasonLabel(0.0)
        label = Gtk.Label.new(title)
        label.set_xalign(0.0)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        texts.set_valign(Gtk.Align.CENTER)
        texts.pack_start(label, False, False, 0)
        texts.pack_start(self.reason, False, False, 0)
        self.pack_start(texts, True, True, 0)
        self.pack_end(self.badge, False, False, 0)

    def set_state(self, state, reason):
        self.badge.set_state(state)
        self.reason.set_reason(reason)


def schema_installed():
    return Gio.SettingsSchemaSource.get_default().lookup(SCHEMA, True) is not None


class PercentSlider(SettingsWidget):
    """A percentage slider in the style of the Cinnamon brightness slider."""

    def __init__(self, label, value, on_changed, minimum=0, maximum=100, min_label=None, max_label=None,
                 with_state=False):
        super().__init__()
        self.set_orientation(Gtk.Orientation.VERTICAL)
        self.set_spacing(0)
        self.on_changed = on_changed
        self.timer = None
        self.pending_value = value
        min_label = "%d%%" % minimum if min_label is None else min_label
        max_label = "%d%%" % maximum if max_label is None else max_label

        title = Gtk.Label()
        title.set_halign(Gtk.Align.CENTER)
        title.set_text(label)

        min_widget = Gtk.Label()
        max_widget = Gtk.Label()
        min_widget.set_alignment(1.0, 0.75)
        max_widget.set_alignment(1.0, 0.75)
        min_widget.set_margin_right(6)
        max_widget.set_margin_left(6)
        min_widget.set_markup("<i><small>%s</small></i>" % GLib.markup_escape_text(min_label))
        max_widget.set_markup("<i><small>%s</small></i>" % GLib.markup_escape_text(max_label))

        self.content_widget = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, minimum, maximum, 5)
        self.content_widget.set_digits(0)
        self.content_widget.set_value_pos(Gtk.PositionType.TOP)
        self.content_widget.connect("format-value", lambda _scale, v: "%d%%" % round(v))
        self.content_widget.set_value(value)

        hbox = self.scale_box = Gtk.Box()
        hbox.pack_start(min_widget, False, False, 0)
        hbox.pack_start(self.content_widget, True, True, 0)
        hbox.pack_start(max_widget, False, False, 0)

        self.pack_start(title, False, False, 0)
        if with_state:
            self.badge = StateBadge()
            self.reason = ReasonLabel(0.5)
            self.pack_start(self.badge, False, False, 4)
            self.pack_start(self.reason, False, False, 0)
        self.pack_start(hbox, True, True, 6)

        self.content_widget.connect("scroll-event", self.on_scroll_event)
        self.value_changed_id = self.content_widget.connect("value-changed", self.apply_later)
        self.connect("destroy", lambda _widget: self.apply_now())

    def set_adjustable(self, adjustable):
        # Title, badge and reason stay readable
        self.scale_box.set_sensitive(adjustable)

    def set_state(self, state, reason):
        self.badge.set_state(state)
        self.reason.set_reason(reason)

    def set_value_silently(self, value):
        if self.timer:
            return  # user is dragging, don't fight them
        self.content_widget.handler_block(self.value_changed_id)
        self.content_widget.set_value(value)
        self.content_widget.handler_unblock(self.value_changed_id)

    def on_scroll_event(self, widget, event):
        found, _dx, dy = event.get_scroll_deltas()
        if found:
            widget.set_value(widget.get_value() - dy * 5)
        return True

    def apply_later(self, *_args):
        # Read the value now: the widget may be destroyed before the timer fires
        self.pending_value = int(round(self.content_widget.get_value()))
        if self.timer:
            GLib.source_remove(self.timer)
        # Short delay: the daemon coalesces values anyway, the picture should follow the slider
        self.timer = GLib.timeout_add(120, self.on_timer)

    def on_timer(self):
        self.timer = None
        self.on_changed(self.pending_value)
        return False

    def apply_now(self):
        if self.timer:
            GLib.source_remove(self.timer)
            self.on_timer()


class MonitorDimSwitch(Switch):
    """Switch that removes/adds one monitor from the idle-dim-excluded list."""

    def __init__(self, label, output, settings):
        super().__init__(label)
        self.output = output
        self.settings = settings
        self.content_widget.set_active(output not in settings.get_strv("idle-dim-excluded"))
        self.content_widget.connect("notify::active", self.on_toggled)

    def on_toggled(self, *_args):
        excluded = [o for o in self.settings.get_strv("idle-dim-excluded") if o != self.output]
        if not self.content_widget.get_active():
            excluded.append(self.output)
        self.settings.set_strv("idle-dim-excluded", excluded)


class BrightnessPage:
    def __init__(self, page):
        self.page = page
        self.settings = Gio.Settings.new(SCHEMA)
        self.monitor_sliders = {}
        self.state_rows = {}
        self.shown_layout = None
        self.monitors = None        # last known (name, title, state, reason, method)
        self.request = 0
        self.waiting = False
        self.check_source = None
        install_css()

        self.proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_AUTO_START | Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
            None, config.DBUS_NAME, config.DBUS_PATH, config.DBUS_IFACE, None)
        self.proxy.connect("g-signal", self.on_daemon_signal)
        self.proxy.connect("notify::g-name-owner", lambda *_a: self.refresh_monitors())

        self.has_monitors = False
        self.build()
        self.refresh_monitors()
        # cinnamon-settings calls show_all() after building the page; fix visibility afterwards
        GLib.idle_add(self.update_visibility)
        self.settings.connect("changed::monitor-brightness", self.on_monitor_values_changed)
        page.connect("map", self.on_map)
        page.connect("unmap", self.on_unmap)

    # ---- layout ------------------------------------------------------------

    def build(self):
        size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

        section = self.page.add_section(_("Monitor brightness"))
        section.add_row(GSettingsComboBox(_("Adjust brightness for"), SCHEMA, "brightness-mode",
                                          BRIGHTNESS_MODE_OPTIONS, size_group=size_group))

        all_slider = PercentSlider(_("Brightness of all monitors"), self.settings.get_int("brightness-all"),
                                   lambda v: self.settings.set_int("brightness-all", v))
        self.settings.connect("changed::brightness-all",
                              lambda s, k: all_slider.set_value_silently(s.get_int(k)))
        section.add_reveal_row(all_slider, SCHEMA, "brightness-mode", ["all"])

        method = GSettingsComboBox(_("Control method"), SCHEMA, "control-method", CONTROL_METHOD_OPTIONS,
                                   size_group=size_group)
        method.set_tooltip_text(_("Only the monitor backlight (DDC/CI) reduces power consumption. "
                                  "Software dimming merely darkens the picture."))
        section.add_row(method)

        self.status_label = section.add_note("")
        self.status_label.set_margin_top(4)

        self.start_button = Gtk.Button.new_with_label(_("Start brightness service"))
        self.start_button.set_halign(Gtk.Align.START)
        self.start_button.set_no_show_all(True)
        self.start_button.connect("clicked", self.on_start_clicked)
        section.add(self.start_button)

        self.rescan_button = Gtk.Button.new_with_label(_("Detect monitors again"))
        self.rescan_button.set_halign(Gtk.Align.START)
        self.rescan_button.set_no_show_all(True)
        self.rescan_button.connect("clicked", lambda _button: self.call_daemon("Rescan"))
        section.add(self.rescan_button)

        self.state_section = self.page.add_reveal_section(_("Control per monitor"), SCHEMA,
                                                          "brightness-mode", ["all"])

        self.individual_section = self.page.add_reveal_section(_("Brightness per monitor"), SCHEMA,
                                                               "brightness-mode", ["individual"])

        section = self.page.add_section(_("Dim when inactive"),
                                        _("Dims the monitors when there is no real mouse or keyboard input "
                                          "and restores them on the next real input."))
        section.add_row(GSettingsSwitch(_("Dim monitors when inactive"), SCHEMA, "idle-dim-enabled"))
        section.add_reveal_row(GSettingsComboBox(_("Dim after inactive for"), SCHEMA, "idle-dim-time",
                                                 DIM_DELAY_OPTIONS, valtype=int, size_group=size_group),
                               SCHEMA, "idle-dim-enabled")

        intensity = PercentSlider(_("Dimming intensity"), self.settings.get_int("idle-dim-intensity"),
                                  lambda v: self.settings.set_int("idle-dim-intensity", v),
                                  minimum=5, maximum=100, min_label=_("Slight"), max_label=_("Strong"))
        self.settings.connect("changed::idle-dim-intensity",
                              lambda s, k: intensity.set_value_silently(s.get_int(k)))
        section.add_reveal_row(intensity, SCHEMA, "idle-dim-enabled")

        keyboard = GSettingsSwitch(_("Keyboard input also counts as activity"), SCHEMA, "idle-dim-keyboard")
        keyboard.set_tooltip_text(_("Synthetic input from tools such as xdotool or remote desktops is always ignored."))
        section.add_reveal_row(keyboard, SCHEMA, "idle-dim-enabled")

        inhibit = GSettingsSwitch(_("Don't dim while an application prevents it"), SCHEMA, "idle-dim-respect-inhibit")
        inhibit.set_tooltip_text(_("For example during video playback."))
        section.add_reveal_row(inhibit, SCHEMA, "idle-dim-enabled")

        section.add_reveal_row(GSettingsSwitch(_("Fade out smoothly"), SCHEMA, "idle-dim-fade"),
                               SCHEMA, "idle-dim-enabled")

        self.dim_section = self.page.add_reveal_section(_("Monitors to dim"), SCHEMA, "idle-dim-enabled")

    @staticmethod
    def clear_section(section):
        for child in section.box.get_children():
            child.destroy()
        section.need_separator = False

    # ---- daemon --------------------------------------------------------------

    def refresh_monitors(self):
        """Ask the service for the monitors; the answer is shown by show_monitors()."""
        self.request += 1
        if self.proxy.get_name_owner() is None:
            self.show_monitors(None)
        else:
            self.waiting = True
            self.proxy.call("GetMonitorDetails", None, Gio.DBusCallFlags.NO_AUTO_START, 2000, None,
                            self.on_details, self.request)
        return False

    def on_details(self, proxy, result, request):
        if request != self.request:
            return
        try:
            details = proxy.call_finish(result).unpack()[0]
        except GLib.Error as e:
            if e.matches(Gio.dbus_error_quark(), Gio.DBusError.UNKNOWN_METHOD):
                # Version 1.0 keeps running until the next login after an update. What it
                # reports is not live, so only the names are used.
                proxy.call("GetMonitors", None, Gio.DBusCallFlags.NO_AUTO_START, 2000, None,
                           self.on_legacy_monitors, request)
            elif Gio.DBusError.get_remote_error(e) == config.DBUS_ERROR_DETECTING:
                # MonitorsChanged follows
                self.show_monitors([], _("The monitors are being detected."))
            else:
                self.on_no_reply()
            return
        self.show_monitors([self.describe(m["name"], m["display-name"], m["state"], m["reason"], m["state"])
                            for m in details])

    def on_legacy_monitors(self, proxy, result, request):
        if request != self.request:
            return
        try:
            monitors = proxy.call_finish(result).unpack()[0]
        except GLib.Error:
            self.on_no_reply()
            return
        self.show_monitors([self.describe(name, display_name, STATE_UNKNOWN, REASON_OUTDATED, method)
                            for name, display_name, method, _base in monitors])

    def on_no_reply(self):
        if self.proxy.get_name_owner() is None:
            self.show_monitors(None)
        else:
            self.show_monitors([(name, title, STATE_UNKNOWN, REASON_NO_REPLY, method)
                                for name, title, _state, _reason, method in self.monitors or []],
                               REASONS[REASON_NO_REPLY])

    @staticmethod
    def describe(name, display_name, state, reason, method):
        title = "%s (%s)" % (display_name, name) if display_name != name else name
        return name, title, state, reason, method

    def call_daemon(self, method):
        if self.proxy.get_name_owner() is not None:
            self.proxy.call(method, None, Gio.DBusCallFlags.NO_AUTO_START, -1, None, None)

    def on_daemon_signal(self, _proxy, _sender, signal_name, _params):
        if signal_name in ("MonitorsChanged", "MonitorStatesChanged"):
            self.refresh_monitors()

    def on_map(self, _page):
        # show_all() ran since the page was last visible
        self.update_visibility()
        if self.monitors:
            # What was shown last may be long out of date
            self.show_monitors([(name, title, STATE_UNKNOWN, config.REASON_CHECKING, method)
                                for name, title, _state, _reason, method in self.monitors])
        self.check_now()
        if not self.check_source:
            self.check_source = GLib.timeout_add_seconds(CHECK_INTERVAL_S, self.check_now)

    def on_unmap(self, _page):
        if self.check_source:
            GLib.source_remove(self.check_source)
            self.check_source = None

    def check_now(self):
        # Changes arrive as a signal; asking anyway notices a service that no longer replies
        self.call_daemon("Check")
        if not self.waiting:
            self.refresh_monitors()
        return True

    def on_start_clicked(self, _button):
        try:
            subprocess.Popen([DAEMON_PATH], start_new_session=True)
        except OSError as e:
            self.status_label.set_text(str(e))

    def show_monitors(self, monitors, empty_text=None):
        self.waiting = False
        self.monitors = monitors
        # Rebuild the rows only if needed, a rebuild would interrupt a slider being dragged
        layout = [(name, title, method == config.METHOD_GAMMA)
                  for name, title, _state, _reason, method in monitors or []]
        if layout != self.shown_layout:
            self.shown_layout = layout
            self.build_monitor_rows(monitors or [])

        for name, _title, state, reason, method in monitors or []:
            self.monitor_sliders[name].set_state(state, reason)
            self.monitor_sliders[name].set_adjustable(method != config.METHOD_NONE)
            self.state_rows[name].set_state(state, reason)

        self.has_monitors = bool(monitors)
        if not monitors and empty_text:
            self.status_label.set_text(empty_text)
        else:
            self.status_label.set_markup(self.status_markup(monitors))
        self.update_visibility()

    def build_monitor_rows(self, monitors):
        for section in (self.state_section, self.individual_section, self.dim_section):
            self.clear_section(section)
        self.monitor_sliders = {}
        self.state_rows = {}

        values = self.settings.get_value("monitor-brightness").unpack()
        for name, title, _state, _reason, method in monitors:
            slider = PercentSlider(title, values.get(name, 100), lambda v, n=name: self.set_monitor_value(n, v),
                                   minimum=config.GAMMA_MIN_PERCENT if method == config.METHOD_GAMMA else 0,
                                   with_state=True)
            self.individual_section.add_row(slider)
            self.monitor_sliders[name] = slider

            row = MonitorStateRow(title)
            self.state_section.add_row(row)
            self.state_rows[name] = row

            self.dim_section.add_row(MonitorDimSwitch(title, name, self.settings))

    def update_visibility(self):
        running = self.proxy.get_name_owner() is not None
        self.start_button.set_visible(not running)
        self.rescan_button.set_visible(running)
        for sec in (self.state_section, self.individual_section, self.dim_section):
            if self.has_monitors:
                sec.show_all()
            else:
                sec.hide()
        return False

    @staticmethod
    def status_markup(monitors):
        """Legend that explains the states currently in use."""
        if monitors is None:
            return GLib.markup_escape_text(_("The brightness service is not running."))
        if not monitors:
            return GLib.markup_escape_text(_("No monitors found."))
        used = {monitor[2] for monitor in monitors}
        lines = []
        for state, info in STATES.items():
            if state in used:
                lines.append("<span foreground='#ffffff' background='%s'> %s </span>  %s" %
                             (info.color, GLib.markup_escape_text(info.badge),
                              GLib.markup_escape_text(info.explanation)))
                if info.hint:
                    lines.append("<small>%s</small>" % GLib.markup_escape_text(info.hint))
        return "\n".join(lines)

    def set_monitor_value(self, name, value):
        values = dict(self.settings.get_value("monitor-brightness").unpack())
        values[name] = value
        self.settings.set_value("monitor-brightness", GLib.Variant("a{si}", values))

    def on_monitor_values_changed(self, settings, key):
        values = settings.get_value(key).unpack()
        for name, slider in self.monitor_sliders.items():
            if name in values:
                slider.set_value_silently(values[name])


def integrate(module, power_title):
    """Add the brightness page to an already built Power Management module."""
    if not schema_installed():
        print("cinnamon-energy-extension: schema %s not installed" % SCHEMA)
        return

    side_page = module.sidePage
    stack = side_page.stack
    if stack is None or stack not in side_page.widgets:
        # Upstream showed the power page alone (no battery, no backlight): put it into a stack
        if stack is None or stack.get_children():
            stack = SettingsStack()
        pages = list(side_page.widgets)
        side_page.widgets = [stack]
        for index, widget in enumerate(pages):
            stack.add_titled(widget, "power" if index == 0 else "power-%d" % index, power_title)
        side_page.stack = stack

    page = stack.get_child_by_name("brightness")
    if page is None:
        page = SettingsPage()
        stack.add_titled(page, "brightness", _("Brightness"))

    module.energy_brightness_page = BrightnessPage(page)
    side_page.keywords = "%s, %s" % (side_page.keywords, _("monitor, display, dim, idle, inactive, DDC"))
