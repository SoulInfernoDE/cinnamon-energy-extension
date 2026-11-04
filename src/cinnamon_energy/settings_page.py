"""Brightness / dimming page for the Cinnamon "Power Management" settings module.

Built only from the widgets cinnamon-settings itself uses (xapp.GSettingsWidgets),
so it looks and behaves like the rest of System Settings.
"""

import os
import subprocess

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk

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


def schema_installed():
    return Gio.SettingsSchemaSource.get_default().lookup(SCHEMA, True) is not None


class PercentSlider(SettingsWidget):
    """A percentage slider in the style of the Cinnamon brightness slider."""

    def __init__(self, label, value, on_changed, minimum=0, maximum=100, min_label=None, max_label=None,
                 sublabel=None):
        super().__init__()
        self.set_orientation(Gtk.Orientation.VERTICAL)
        self.set_spacing(0)
        self.on_changed = on_changed
        self.timer = None
        min_label = "%d%%" % minimum if min_label is None else min_label
        max_label = "%d%%" % maximum if max_label is None else max_label

        title = Gtk.Label()
        title.set_halign(Gtk.Align.CENTER)
        if sublabel:
            title.set_markup("%s\n<small><span alpha='70%%'>%s</span></small>" %
                             (GLib.markup_escape_text(label), GLib.markup_escape_text(sublabel)))
            title.set_justify(Gtk.Justification.CENTER)
        else:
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

        hbox = Gtk.Box()
        hbox.pack_start(min_widget, False, False, 0)
        hbox.pack_start(self.content_widget, True, True, 0)
        hbox.pack_start(max_widget, False, False, 0)

        self.pack_start(title, False, False, 0)
        self.pack_start(hbox, True, True, 6)

        self.content_widget.connect("scroll-event", self.on_scroll_event)
        self.value_changed_id = self.content_widget.connect("value-changed", self.apply_later)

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
        def apply():
            self.timer = None
            self.on_changed(int(round(self.content_widget.get_value())))
            return False

        if self.timer:
            GLib.source_remove(self.timer)
        # Short delay: the daemon coalesces values anyway, the picture should follow the slider
        self.timer = GLib.timeout_add(120, apply)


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
        self.settings.connect("changed::control-method", lambda *_a: GLib.timeout_add(2500, self.refresh_monitors))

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
        self.status_label.get_style_context().add_class("dim-label")
        self.status_label.set_margin_top(4)

        self.start_button = Gtk.Button.new_with_label(_("Start brightness service"))
        self.start_button.set_halign(Gtk.Align.START)
        self.start_button.set_no_show_all(True)
        self.start_button.connect("clicked", self.on_start_clicked)
        section.add(self.start_button)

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
            section.box.remove(child)
        section.need_separator = False

    # ---- daemon --------------------------------------------------------------

    def daemon_monitors(self):
        if self.proxy.get_name_owner() is None:
            return None
        try:
            result = self.proxy.call_sync("GetMonitors", None, Gio.DBusCallFlags.NONE, 2000, None)
            return result.unpack()[0]
        except GLib.Error:
            return None

    def on_daemon_signal(self, _proxy, _sender, signal_name, _params):
        if signal_name == "MonitorsChanged":
            self.refresh_monitors()

    def on_start_clicked(self, _button):
        try:
            subprocess.Popen([DAEMON_PATH], start_new_session=True)
        except OSError as e:
            self.status_label.set_text(str(e))

    def refresh_monitors(self):
        monitors = self.daemon_monitors()
        self.clear_section(self.individual_section)
        self.clear_section(self.dim_section)
        self.monitor_sliders = {}

        if monitors is None:
            self.status_label.set_markup(_("The brightness service is not running."))
            self.has_monitors = False
            self.update_visibility()
            return False
        self.has_monitors = bool(monitors)

        values = self.settings.get_value("monitor-brightness").unpack()
        hardware, software, unsupported = [], [], []
        for name, display_name, method, _base in monitors:
            title = "%s (%s)" % (display_name, name) if display_name != name else name
            if method == config.METHOD_DDC:
                hardware.append(display_name)
                sub = _("Monitor backlight (DDC/CI)")
            elif method == config.METHOD_GAMMA:
                software.append(display_name)
                sub = _("Software dimming - no energy saving")
            else:
                unsupported.append(display_name)
                sub = _("Not adjustable")

            slider = PercentSlider(title, values.get(name, 100), lambda v, n=name: self.set_monitor_value(n, v),
                                   minimum=config.GAMMA_MIN_PERCENT if method == config.METHOD_GAMMA else 0,
                                   sublabel=sub)
            slider.set_sensitive(method != config.METHOD_NONE)
            self.individual_section.add_row(slider)
            self.monitor_sliders[name] = slider

            self.dim_section.add_row(MonitorDimSwitch(title, name, self.settings))

        self.update_visibility()
        self.status_label.set_markup(self.status_text(hardware, software, unsupported))
        return False

    def update_visibility(self):
        running = self.proxy.get_name_owner() is not None
        self.start_button.set_visible(not running)
        for sec in (self.individual_section, self.dim_section):
            if self.has_monitors:
                sec.show_all()
            else:
                sec.hide()
        return False

    def status_text(self, hardware, software, unsupported):
        lines = []
        if hardware:
            lines.append(_("Backlight control (saves energy): %s") % GLib.markup_escape_text(", ".join(hardware)))
        if software:
            lines.append(_("Software dimming only (no energy saving): %s") % GLib.markup_escape_text(", ".join(software)))
        if unsupported:
            lines.append(_("Not adjustable: %s") % GLib.markup_escape_text(", ".join(unsupported)))
        if software and self.settings.get_string("control-method") != "gamma":
            lines.append(_("Tip: enable DDC/CI in the monitor's on-screen menu to control its backlight."))
        if not lines:
            lines.append(_("No monitors found."))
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
