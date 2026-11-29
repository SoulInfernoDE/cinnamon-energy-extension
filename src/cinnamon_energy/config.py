"""Shared constants and translation setup."""

import gettext
import os

APP_NAME = "Cinnamon Energy Extension"
GETTEXT_DOMAIN = "cinnamon-energy-extension"
LOCALE_DIR = os.environ.get("CINNAMON_ENERGY_LOCALE_DIR", "/usr/share/locale")

SCHEMA_ID = "io.github.soulinfernode.cinnamon-energy"

DBUS_NAME = "io.github.soulinfernode.CinnamonEnergy"
DBUS_PATH = "/io/github/soulinfernode/CinnamonEnergy"
DBUS_IFACE = "io.github.soulinfernode.CinnamonEnergy"
# Error of GetMonitorDetails until the first detection has finished
DBUS_ERROR_DETECTING = DBUS_IFACE + ".Error.Detecting"

DBUS_XML = """
<node>
  <interface name="io.github.soulinfernode.CinnamonEnergy">
    <method name="GetMonitors">
      <arg type="a(sssi)" name="monitors" direction="out"/>
    </method>
    <!-- Like GetMonitors, plus the live state and its reason. Keys: name,
         display-name, state, reason (strings) and brightness (int32). -->
    <method name="GetMonitorDetails">
      <arg type="aa{sv}" name="monitors" direction="out"/>
    </method>
    <!-- Ask the hardware-controlled monitors whether they still answer -->
    <method name="Check"/>
    <method name="GetDimmed">
      <arg type="b" name="dimmed" direction="out"/>
    </method>
    <method name="Rescan"/>
    <signal name="MonitorsChanged"/>
    <signal name="MonitorStatesChanged"/>
    <signal name="DimmedChanged">
      <arg type="b" name="dimmed"/>
    </signal>
  </interface>
</node>
"""

# Control methods per monitor
METHOD_DDC = "ddc"
METHOD_GAMMA = "gamma"
METHOD_NONE = "none"

# Live states reported per monitor: the method in use, or one of these while a
# hardware-controlled monitor cannot be vouched for.
STATE_ERROR = "error"           # does not answer
STATE_IGNORED = "ignored"       # answers, but did not carry out the last change
STATE_UNKNOWN = "unknown"       # has not answered recently enough to tell

# An answer older than this no longer proves that the hardware is under control
FRESH_S = 15

# Why a monitor is not (or currently not) controlled through its hardware
REASON_NONE = ""
REASON_FORCED = "forced"                  # software selected by the user
REASON_NO_ACCESS = "no-access"            # no usable /dev/i2c-* device
REASON_NO_EDID = "no-edid"                # monitor cannot be matched to a bus
REASON_NO_ANSWER = "no-answer"            # probed, but no DDC/CI brightness
REASON_NOT_RESPONDING = "not-responding"  # worked before, fails now
REASON_IGNORED = "ignored"                # writes have no effect
REASON_UNPROVEN = "unproven"              # ignored an earlier change, no telling whether it still does
REASON_CHECKING = "checking"              # waiting for an answer
REASON_NO_GAMMA = "no-gamma"              # driver has no gamma ramp for this output
REASON_AMBIGUOUS = "ambiguous"            # identical monitors that cannot be told apart
REASON_MIRRORED = "mirrored"              # shares its picture with a hardware-controlled monitor

# Software (gamma) dimming never goes below this factor so the screen stays readable
GAMMA_MIN_PERCENT = 10

_translation = gettext.translation(GETTEXT_DOMAIN, LOCALE_DIR, fallback=True)


def _(message):
    return _translation.gettext(message)


def N_(message):
    return message
