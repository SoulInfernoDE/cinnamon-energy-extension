"""X11 access: monitor enumeration (RandR), gamma ramps and raw input events (XInput2)."""

import logging
import struct

from gi.repository import GLib
from Xlib import X, display as xdisplay
from Xlib import error as xerror
from Xlib.ext import randr, xinput
from Xlib.ext.ge import GenericEventCode

from . import edid as edid_mod

log = logging.getLogger(__name__)

POINTER_MASK = xinput.RawMotionMask | xinput.RawButtonPressMask
KEYBOARD_MASK = xinput.RawKeyPressMask
RANDR_EVENTS = ("ScreenChangeNotify", "CrtcChangeNotify", "OutputChangeNotify")


def raw_sourceid(event):
    """Physical (slave) device of an XI2 raw event.

    python-xlib does not decode raw events; the payload after evtype is
    deviceid(2) time(4) detail(4) sourceid(2) ...
    """
    data = event.data
    if hasattr(data, "sourceid"):
        return data.sourceid
    try:
        return struct.unpack_from("=H", data, 10)[0]
    except (struct.error, TypeError):
        return None


class Output:
    def __init__(self, name, crtc, edid, primary):
        self.name = name
        self.crtc = crtc
        self.edid = edid
        self.primary = primary
        self.display_name = edid_mod.display_name(edid, name)


class QueuedEvents(GLib.Source):
    """Dispatches events that arrived together with the reply to a request.

    python-xlib puts those into its queue, where watching the socket for
    readable data would never notice them.
    """

    def __init__(self, display):
        super().__init__()
        self.display = display

    def prepare(self):
        return bool(self.display.display.event_queue), -1

    def check(self):
        return bool(self.display.display.event_queue)

    def dispatch(self, callback, args):
        return callback(*args)

    def finalize(self):
        pass


class X11Session:
    """Owns the X connection and dispatches its events from the GLib main loop."""

    def __init__(self, on_activity, on_outputs_changed, on_connection_lost=lambda: None):
        self.on_connection_lost = on_connection_lost
        self.on_activity = on_activity
        self.on_outputs_changed = on_outputs_changed

        self.display = xdisplay.Display()
        self.root = self.display.screen().root
        self.edid_atom = self.display.intern_atom("EDID")

        xi = self.display.query_extension("XInputExtension")
        if not xi.present:
            raise RuntimeError("XInput extension missing")
        self.xi_opcode = xi.major_opcode
        # Announce XI 2.2 so raw events keep arriving while another client holds a grab
        version = xinput.XIQueryVersion(display=self.display.display, opcode=self.xi_opcode,
                                        major_version=2, minor_version=2)
        log.debug("XInput %d.%d", version.major_version, version.minor_version)

        self.real_pointers = set()
        self.real_keyboards = set()
        self.count_keyboard = False
        self.listening = False
        self._selected_mask = None
        self._rescan_source = None

        self.root.xrandr_select_input(randr.RRScreenChangeNotifyMask | randr.RROutputChangeNotifyMask)
        self.update_devices()
        self._apply_selection()

        GLib.io_add_watch(self.display.fileno(), GLib.PRIORITY_DEFAULT,
                          GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL, self._on_x_readable)
        self._queued_events = QueuedEvents(self.display)
        self._queued_events.set_callback(self._on_x_readable)
        self._queued_events.attach(None)
        self.display.flush()

    # ---- input devices -------------------------------------------------

    def update_devices(self):
        """Remember the slave devices that are physical hardware.

        Synthetic input (xdotool, remote desktop, mouse jigglers ...) always
        arrives through the "Virtual core XTEST" devices, which are ignored.
        """
        pointers, keyboards = set(), set()
        for dev in self.display.xinput_query_device(xinput.AllDevices).devices:
            name = dev.name.decode(errors="replace") if isinstance(dev.name, bytes) else dev.name
            if "XTEST" in name:
                continue
            if dev.use == xinput.SlavePointer:
                pointers.add(dev.deviceid)
            elif dev.use == xinput.SlaveKeyboard:
                keyboards.add(dev.deviceid)
        self.real_pointers = pointers
        self.real_keyboards = keyboards
        log.debug("Real pointer devices: %s, keyboards: %s", sorted(pointers), sorted(keyboards))

    def set_listening(self, listening, count_keyboard):
        """Select raw input events only while they are needed (saves CPU)."""
        self.listening = listening
        self.count_keyboard = count_keyboard
        self._apply_selection()

    def _apply_selection(self):
        mask = 0
        if self.listening:
            mask = POINTER_MASK | (KEYBOARD_MASK if self.count_keyboard else 0)
        if mask == self._selected_mask:
            return
        self._selected_mask = mask
        self.root.xinput_select_events([
            (xinput.AllMasterDevices, mask),
            (xinput.AllDevices, xinput.HierarchyChangedMask),
        ])
        self.display.flush()

    # ---- event loop ------------------------------------------------------

    def _on_x_readable(self, *_args):
        activity = False
        outputs_changed = False
        try:
            while self.display.pending_events():
                event = self.display.next_event()
                if event.type == GenericEventCode and event.extension == self.xi_opcode:
                    evtype = event.evtype
                    if evtype in (xinput.RawMotion, xinput.RawButtonPress):
                        if raw_sourceid(event) in self.real_pointers:
                            activity = True
                    elif evtype == xinput.RawKeyPress:
                        if self.count_keyboard and raw_sourceid(event) in self.real_keyboards:
                            activity = True
                    elif evtype == xinput.HierarchyChanged:
                        self.update_devices()
                elif type(event).__name__ in RANDR_EVENTS:
                    outputs_changed = True
        except xerror.ConnectionClosedError:
            log.error("Lost the connection to the X server")
            self._queued_events.destroy()
            self.on_connection_lost()
            return False
        except Exception:
            log.exception("Error while reading X events")

        if activity:
            self.on_activity()
        if outputs_changed:
            self._schedule_rescan()
        return True

    def _schedule_rescan(self):
        if self._rescan_source:
            GLib.source_remove(self._rescan_source)

        def fire():
            self._rescan_source = None
            self.on_outputs_changed()
            return False

        self._rescan_source = GLib.timeout_add(1500, fire)

    # ---- outputs ---------------------------------------------------------

    def outputs(self):
        """All connected outputs; crtc is 0 for those that are switched off."""
        result = []
        res = self.root.xrandr_get_screen_resources_current()
        try:
            primary = self.root.xrandr_get_output_primary().output
        except Exception:
            primary = 0
        for output in res.outputs:
            info = self.display.xrandr_get_output_info(output, res.config_timestamp)
            if info.connection != randr.Connected:
                continue
            try:
                prop = self.display.xrandr_get_output_property(output, self.edid_atom, X.AnyPropertyType, 0, 64)
                edid = edid_mod.base_block(bytes(prop.value)) if prop and prop.value else None
            except Exception:
                edid = None
            result.append(Output(info.name, info.crtc, edid, output == primary))
        result.sort(key=lambda o: (not o.primary, o.name))
        return result


class GammaControl:
    """Software brightness through the CRTC gamma ramp.

    Only changes how bright the picture looks; the backlight keeps running at
    full power. Other gamma users (night light, colour profiles) are respected:
    when the ramp was changed by someone else it becomes the new base.
    """

    def __init__(self, session):
        self.session = session
        self.base = {}
        self.last_set = {}

    def _ramp(self, crtc):
        g = self.session.display.xrandr_get_crtc_gamma(crtc)
        return (list(g.red), list(g.green), list(g.blue))

    def supported(self, crtc):
        """False if the driver has no gamma ramp for this CRTC (software dimming has no effect)."""
        try:
            return self.session.display.xrandr_get_crtc_gamma_size(crtc).size > 1
        except Exception as e:
            log.warning("Reading gamma size of CRTC %d failed: %s", crtc, e)
            return False

    def set_percent(self, crtc, percent):
        try:
            current = self._ramp(crtc)
        except Exception as e:
            log.warning("Reading gamma of CRTC %d failed: %s", crtc, e)
            return
        if crtc not in self.base or current != self.last_set.get(crtc):
            self.base[crtc] = current
        factor = max(0.0, min(1.0, percent / 100.0))
        new = tuple([min(65535, int(v * factor)) for v in channel] for channel in self.base[crtc])
        if new == current:
            self.last_set[crtc] = new
            return
        size = len(new[0])
        self.session.display.xrandr_set_crtc_gamma(crtc, size, new[0], new[1], new[2])
        self.session.display.flush()
        self.last_set[crtc] = new

    def drifted(self, crtc):
        """True if someone else replaced our ramp (e.g. night light)."""
        if crtc not in self.last_set:
            return False
        try:
            return self._ramp(crtc) != self.last_set[crtc]
        except Exception:
            return False

    def restore(self, crtc):
        if crtc in self.base:
            self.set_percent(crtc, 100)

    def restore_all(self):
        for crtc in list(self.base):
            try:
                self.restore(crtc)
            except Exception:
                pass
