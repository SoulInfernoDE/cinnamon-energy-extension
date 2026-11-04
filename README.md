# Cinnamon Energy Extension

[Deutsch](README.de.md)

Unofficial, not affiliated with Linux Mint.

Adds a **Brightness** page to **System Settings → Power Management** in Linux Mint Cinnamon:

- **Monitor brightness** for all monitors together or for each monitor separately (sliders).
- **Dim when inactive**: after a chosen time without *real* input the monitors are dimmed
  (adjustable intensity) and restored on the next real mouse movement, click or – optionally – key press.
  Synthetic input (xdotool, remote desktop tools, mouse jigglers – everything that goes through
  the X server's XTEST devices) is ignored.
- Monitors can be excluded from dimming individually.
- Applications that inhibit idleness (for example video players) prevent dimming (can be switched off).

The page is built from the same widgets as the rest of Cinnamon's System Settings and follows the system language.

![Brightness page in Power Management](docs/screenshot.png)

## Saving energy

External monitors are controlled over **DDC/CI**. This changes the monitor's backlight and
therefore really lowers its power consumption. Monitors that do not support DDC/CI fall back to
**software dimming** (gamma ramp): the picture gets darker, but the backlight keeps running at full power.
The page shows which method each monitor uses.

If a monitor shows "Software dimming", enable *DDC/CI* in its on-screen menu and press
*Start brightness service* or log in again.

Built-in laptop panels are left to Cinnamon's own backlight control.

## Requirements

- Linux Mint 21/22 with Cinnamon 6.x, **X11 session** (Wayland is not supported)
- `python3-xlib`, `python3-xapp`, `python3-gi` (installed automatically as package dependencies)

## Installation

Download the `.deb` from the [latest release](https://github.com/SoulInfernoDE/cinnamon-energy-extension/releases/latest) and install it:

```bash
wget https://github.com/SoulInfernoDE/cinnamon-energy-extension/releases/download/v1.0.0/cinnamon-energy-extension_1.0.0_all.deb
sudo apt install ./cinnamon-energy-extension_1.0.0_all.deb
```

Or build it yourself with `make deb` (the package ends up in `build/`).

Then log out and back in (starts the brightness service and applies the i2c permissions).

The package

- installs the service to `/usr/lib/cinnamon-energy-extension/` and starts it with the session (`/etc/xdg/autostart`),
- diverts Cinnamon's `cs_power.py` with `dpkg-divert` and installs a small wrapper that loads the original
  module unchanged and only adds the new page – Cinnamon updates keep working and cannot overwrite the wrapper,
- installs a udev rule that gives the logged-in user access to the i2c buses of graphics adapters (DDC/CI)
  and loads the `i2c-dev` kernel module.

## Uninstallation

```bash
sudo apt remove cinnamon-energy-extension
```

The original `cs_power.py` is restored automatically.

## Settings

All settings are stored in GSettings under `io.github.soulinfernode.cinnamon-energy`:

```bash
gsettings list-recursively io.github.soulinfernode.cinnamon-energy
```

## Troubleshooting

Run the service in the foreground with debug output:

```bash
pkill -f cinnamon-energy-daemon; /usr/lib/cinnamon-energy-extension/cinnamon-energy-daemon --debug
```

Check that the i2c buses are accessible (an ACL for your user must be listed):

```bash
getfacl /dev/i2c-* 2>/dev/null | grep -B3 "user:$USER"
```

## Development

```bash
make            # compile translations
make pot        # update po/cinnamon-energy-extension.pot and merge it into the .po files
make deb        # build the package
```

Translations live in `po/`; English is the source and fallback language.

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).
