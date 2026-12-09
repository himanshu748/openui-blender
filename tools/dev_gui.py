"""Launch helper for local development/recording.

Run:
  blender --python tools/dev_gui.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "addon"))

import bpy  # noqa: E402

import openui_blender  # noqa: E402
from openui_blender.studio import prepare_studio  # noqa: E402


openui_blender.register()
prepare_studio()

for window in bpy.context.window_manager.windows:
    for area in window.screen.areas:
        if area.type == "VIEW_3D":
            space = area.spaces.active
            space.show_region_ui = True
            space.shading.type = "MATERIAL"
            area.tag_redraw()

print("OPUI_GUI_READY")
