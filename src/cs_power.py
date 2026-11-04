#!/usr/bin/python3
"""Power Management module with an additional monitor brightness / dimming page.

Installed by cinnamon-energy-extension via dpkg-divert. The original module of
the cinnamon package lives next to this file as cs_power.py.distrib and is
loaded unchanged; this file only extends it. If anything goes wrong while
extending, the original module keeps working as before.
"""

import importlib.machinery
import importlib.util
import os
import sys
import traceback

_HERE = os.path.dirname(os.path.abspath(__file__))
_ORIGINAL = os.environ.get("CINNAMON_ENERGY_ORIGINAL_CS_POWER", os.path.join(_HERE, "cs_power.py.distrib"))
_LIBDIR = os.environ.get("CINNAMON_ENERGY_LIBDIR", "/usr/lib/cinnamon-energy-extension")

_loader = importlib.machinery.SourceFileLoader("cs_power_original", _ORIGINAL)
_spec = importlib.util.spec_from_loader("cs_power_original", _loader)
_original = importlib.util.module_from_spec(_spec)
sys.modules["cs_power_original"] = _original
_loader.exec_module(_original)

# Re-export everything so other code importing cs_power still finds it
globals().update({k: v for k, v in vars(_original).items() if not k.startswith("__")})


class Module(_original.Module):
    def on_module_selected(self):
        if self.loaded:
            return
        super().on_module_selected()
        try:
            if _LIBDIR not in sys.path:
                sys.path.insert(0, _LIBDIR)
            from cinnamon_energy import settings_page
            settings_page.integrate(self, _("Power"))
        except Exception:
            print("cinnamon-energy-extension: could not add the brightness page", file=sys.stderr)
            traceback.print_exc()
