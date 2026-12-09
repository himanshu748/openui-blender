"""Blender panel hosting the native OpenUI renderer."""

from __future__ import annotations

import bpy

from .studio import get_runtime, prepare_studio
from .ui import draw_element, draw_status


class OP_UI_PT_studio(bpy.types.Panel):
    bl_label = "OpenUI Generative UI"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "OpenUI"

    def draw(self, context):
        layout = self.layout
        runtime = get_runtime()

        row = layout.row(align=True)
        row.operator("openui.load_demo", text="Stream Demo", icon="PLAY")
        row.operator("openui.reset_studio", text="", icon="FILE_REFRESH")

        root = runtime.evaluated_root()
        if root is None:
            empty = layout.box()
            empty.label(text="No OpenUI program yet", icon="INFO")
            empty.label(text="Press Stream Demo to watch")
            empty.label(text="native UI appear token by token.")
        else:
            draw_element(layout, root, runtime)

        draw_status(layout, runtime)


class OP_UI_PT_about(bpy.types.Panel):
    bl_label = "Renderer"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "OpenUI"
    bl_parent_id = "OP_UI_PT_studio"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        layout = self.layout
        runtime = get_runtime()
        stats = layout.box()
        stats.label(text="OpenUI Lang 1.0", icon="FILE_TEXT")
        stats.label(text=f"{len(runtime.received_text)} bytes received")
        stats.label(text=f"{len(runtime.result.statements)} statements parsed")
        if runtime.result.incomplete:
            stats.label(text="Pending statement open", icon="TIME")
        layout.operator("openui.restart_stream", text="Replay Stream", icon="FILE_REFRESH")


CLASSES = (OP_UI_PT_studio, OP_UI_PT_about)
