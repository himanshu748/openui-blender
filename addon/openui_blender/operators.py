"""Blender operators that connect UILayout interaction to the OpenUI runtime."""

from __future__ import annotations

from pathlib import Path

import bpy

from .runtime import element_at_path
from .studio import get_runtime, prepare_studio
from .vendor.genui.lang.values import Binding, Element

_PLAYBACK = {"running": False, "chunks": [], "index": 0, "timer": None}


def tag_redraw() -> None:
    for wm in bpy.data.window_managers:
        for window in wm.windows:
            screen = window.screen
            if screen:
                for area in screen.areas:
                    area.tag_redraw()


def chunks_for_stream(text: str) -> list[str]:
    chunks = []
    widths = [18, 31, 47, 76, 47, 31]
    pos = 0
    step = 0
    while pos < len(text):
        width = widths[step % len(widths)]
        chunks.append(text[pos : pos + width])
        pos += width
        step += 1
    return chunks


def playback_tick():
    runtime = get_runtime()
    if not _PLAYBACK["running"]:
        return None
    if _PLAYBACK["index"] >= len(_PLAYBACK["chunks"]):
        _PLAYBACK["running"] = False
        runtime.end()
        tag_redraw()
        return None
    chunk = _PLAYBACK["chunks"][_PLAYBACK["index"]]
    _PLAYBACK["index"] += 1
    runtime.feed(chunk)
    tag_redraw()
    return 0.055


def start_playback(text: str) -> None:
    runtime = get_runtime()
    runtime.reset()
    _PLAYBACK["chunks"] = chunks_for_stream(text)
    _PLAYBACK["index"] = 0
    _PLAYBACK["running"] = True
    if _PLAYBACK["timer"] is not None:
        try:
            bpy.app.timers.unregister(_PLAYBACK["timer"])
        except Exception:
            pass
    _PLAYBACK["timer"] = playback_tick
    bpy.app.timers.register(playback_tick, first_interval=0.05)


def refresh_tick():
    runtime = get_runtime()
    events = runtime.run_due_refreshes()
    try:
        from .monid_actions import process_completed_monid_imports

        imported = process_completed_monid_imports(runtime)
    except Exception as exc:
        imported = False
        message = f"Monid import processing failed: {exc}"
        if message not in runtime.host_errors:
            runtime.host_errors.append(message)
    if events or imported:
        tag_redraw()
    return 0.25


def start_refresh_timer() -> None:
    if not bpy.app.timers.is_registered(refresh_tick):
        bpy.app.timers.register(refresh_tick, first_interval=0.25, persistent=True)


def stop_refresh_timer() -> None:
    if bpy.app.timers.is_registered(refresh_tick):
        bpy.app.timers.unregister(refresh_tick)


class OP_UI_OT_trigger_action(bpy.types.Operator):
    bl_idname = "openui.trigger_action"
    bl_label = "Run OpenUI Action"
    bl_description = "Run the OpenUI action attached to this component"

    path: bpy.props.StringProperty(default="root")
    prop: bpy.props.StringProperty(default="action")

    def execute(self, context):
        runtime = get_runtime()
        events = runtime.trigger_element_action(self.path, self.prop)
        if events:
            last = events[-1]
            if last.get("type") == "mutation-pending":
                label = "Mutation running…"
            elif last.get("type") == "query-pending":
                label = "Refreshing data…"
            elif last.get("type") == "validation-error":
                label = next(iter(last.get("errors", {}).values()), "Check the highlighted form fields")
            else:
                label = last.get("humanFriendlyMessage") or last.get("type") or "Action complete"
            self.report({"INFO"}, str(label))
        elif runtime.host_errors:
            self.report({"WARNING"}, runtime.host_errors[-1])
        tag_redraw()
        return {"FINISHED"}


class OP_UI_OT_edit_input(bpy.types.Operator):
    bl_idname = "openui.edit_input"
    bl_label = "Edit OpenUI Input"
    bl_description = "Edit this OpenUI input binding"

    path: bpy.props.StringProperty(default="")
    target: bpy.props.StringProperty(default="")
    current_value: bpy.props.StringProperty(default="")
    value: bpy.props.StringProperty(default="")

    def invoke(self, context, event):
        self.value = self.current_value
        if not self.target:
            self.report({"WARNING"}, "This input is not bound to OpenUI state")
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        self.layout.prop(self, "value", text="Value")

    def execute(self, context):
        runtime = get_runtime()
        element = element_at_path(runtime.evaluated_root(), self.path)
        if element is not None and element.statement_id:
            runtime.type_input(element.statement_id, self.value)
        else:
            runtime.set_state(self.target, self.value)
        tag_redraw()
        return {"FINISHED"}


class OP_UI_OT_set_state(bpy.types.Operator):
    bl_idname = "openui.set_state"
    bl_label = "Set OpenUI State"
    bl_options = {"INTERNAL"}

    target: bpy.props.StringProperty(default="")
    value: bpy.props.StringProperty(default="")

    def execute(self, context):
        if self.target:
            get_runtime().set_state(self.target, self.value)
        tag_redraw()
        return {"FINISHED"}


class OP_UI_OT_select_input(bpy.types.Operator):
    bl_idname = "openui.select_input"
    bl_label = "Choose OpenUI Value"
    bl_description = "Choose a value for this OpenUI select binding"

    path: bpy.props.StringProperty(default="")
    target: bpy.props.StringProperty(default="")

    def invoke(self, context, event):
        if not self.target:
            self.report({"WARNING"}, "This select is not bound to OpenUI state")
            return {"CANCELLED"}
        return context.window_manager.invoke_popup(self, width=260)

    def draw(self, context):
        runtime = get_runtime()
        element = element_at_path(runtime.evaluated_root(), self.path)
        if element is None:
            self.layout.label(text="Select is no longer available", icon="ERROR")
            return
        for item in element.props.get("items") or []:
            if not isinstance(item, Element):
                continue
            value = str(item.props.get("value") or "")
            label = str(item.props.get("label") or value)
            op = self.layout.operator("openui.set_state", text=label)
            op.target = self.target
            op.value = value

    def execute(self, context):
        return {"FINISHED"}


class OP_UI_OT_load_demo(bpy.types.Operator):
    bl_idname = "openui.load_demo"
    bl_label = "Stream Lighting Studio Demo"
    bl_description = "Create the studio scene and stream the example OpenUI program"

    def execute(self, context):
        prepare_studio()
        if context.screen:
            for area in context.screen.areas:
                if area.type == "VIEW_3D":
                    space = area.spaces.active
                    space.shading.type = "MATERIAL"
                    space.overlay.show_floor = True
        path = Path(__file__).with_name("demo_program.oui")
        start_playback(path.read_text(encoding="utf-8"))
        self.report({"INFO"}, "Streaming OpenUI into Blender")
        return {"FINISHED"}


class OP_UI_OT_restart_stream(bpy.types.Operator):
    bl_idname = "openui.restart_stream"
    bl_label = "Restart Stream"
    bl_description = "Replay the streamed OpenUI demo"

    def execute(self, context):
        return bpy.ops.openui.load_demo()


class OP_UI_OT_reset_studio(bpy.types.Operator):
    bl_idname = "openui.reset_studio"
    bl_label = "Reset Studio"
    bl_description = "Reset the OpenUI demo scene"

    def execute(self, context):
        from .scene_actions import reset_studio

        reset_studio()
        tag_redraw()
        self.report({"INFO"}, "Studio reset")
        return {"FINISHED"}


CLASSES = (
    OP_UI_OT_trigger_action,
    OP_UI_OT_edit_input,
    OP_UI_OT_set_state,
    OP_UI_OT_select_input,
    OP_UI_OT_load_demo,
    OP_UI_OT_restart_stream,
    OP_UI_OT_reset_studio,
)
