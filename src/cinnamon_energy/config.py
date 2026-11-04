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

DBUS_XML = """
<node>
  <interface name="io.github.soulinfernode.CinnamonEnergy">
    <method name="GetMonitors">
      <arg type="a(sssi)" name="monitors" direction="out"/>
    </method>
    <method name="GetDimmed">
      <arg type="b" name="dimmed" direction="out"/>
    </method>
    <method name="Rescan"/>
    <signal name="MonitorsChanged"/>
    <signal name="DimmedChanged">
      <arg type="b" name="dimmed"/>
    </signal>
  </interface>
</node>
"""

# Control methods reported per monitor
METHOD_DDC = "ddc"
METHOD_GAMMA = "gamma"
METHOD_NONE = "none"

# Software (gamma) dimming never goes below this factor so the screen stays readable
GAMMA_MIN_PERCENT = 10

_translation = gettext.translation(GETTEXT_DOMAIN, LOCALE_DIR, fallback=True)


def _(message):
    return _translation.gettext(message)


def N_(message):
    return message
