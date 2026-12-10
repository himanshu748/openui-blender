"""Recursive native Blender UILayout renderer for evaluated OpenUI elements."""

from __future__ import annotations

from typing import Any

import bpy

from .vendor.genui.lang.values import Binding, Element

CUSTOM_DRAWERS = {}


def register_drawer(type_name: str, drawer) -> None:
    """Register ``drawer(layout, element, runtime, path, form_name)`` for a component."""
    CUSTOM_DRAWERS[type_name] = drawer


def scalar_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def child_path(path: str, prop: str, index: int) -> str:
    return f"{path}/{prop}/{index}"


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def draw_unknown(layout, element: Element, path: str) -> None:
    box = layout.box()
    box.label(text=f"Unsupported component: {element.type_name}", icon="ERROR")
    box.label(text="The host can register a native drawer for this type.")


def draw_element(layout, element: Element, runtime, path: str = "root", form_name: str | None = None) -> None:
    """Draw one component, containing renderer failures to that component."""
    try:
        _draw_element(layout, element, runtime, path, form_name)
        if hasattr(runtime, "render_error_objects"):
            runtime.render_error_objects.pop(path, None)
            runtime.emit_errors_if_changed()
    except Exception as exc:  # generated/host component drawers must never crash Blender
        message = f"render-error {element.type_name} at {path}: {exc}"
        if message not in runtime.host_errors:
            runtime.host_errors.append(message)
        if hasattr(runtime, "render_error_objects"):
            runtime.render_error_objects[path] = {
                "source": "runtime",
                "code": "render-error",
                "component": element.type_name,
                "path": path,
                "message": str(exc),
            }
            runtime.emit_errors_if_changed()
        box = layout.box()
        box.label(text=f"Render error: {element.type_name}", icon="ERROR")
        box.label(text=scalar_text(exc)[:120])


def _draw_element(layout, element: Element, runtime, path: str = "root", form_name: str | None = None) -> None:
    kind = element.type_name
    props = element.props

    custom = CUSTOM_DRAWERS.get(kind)
    if custom is not None:
        custom(layout, element, runtime, path, form_name)
        return

    if kind == "Stack":
        direction = props.get("direction") or "column"
        container = layout.row(align=True) if direction == "row" else layout.column(align=False)
        for i, child in enumerate(as_list(props.get("children"))):
            if isinstance(child, Element):
                draw_element(container, child, runtime, child_path(path, "children", i), form_name)
            elif child is not None:
                container.label(text=scalar_text(child))
        return

    if kind == "Card":
        box = layout.box()
        box.label(text=scalar_text(props.get("title")), icon="RENDERLAYERS")
        children = as_list(props.get("children"))
        if children:
            col = box.column(align=False)
            for i, child in enumerate(children):
                if isinstance(child, Element):
                    draw_element(col, child, runtime, child_path(path, "children", i), form_name)
                elif child is not None:
                    col.label(text=scalar_text(child))
        return

    if kind == "Text":
        text = scalar_text(props.get("text"))
        if props.get("variant") == "heading":
            layout.label(text=text.upper(), icon="SMALL_CAPS")
        else:
            layout.label(text=text)
        return

    if kind == "Tag":
        color = props.get("color")
        icon = {"green": "CHECKMARK", "red": "CANCEL", "gray": "DOT"}.get(color, "DOT")
        row = layout.row(align=True)
        row.label(text=scalar_text(props.get("text")), icon=icon)
        return

    if kind == "Metric":
        box = layout.box()
        row = box.row(align=True)
        row.label(text=scalar_text(props.get("label")))
        row.label(text=scalar_text(props.get("value")), icon="PROPERTIES")
        return

    if kind == "Button":
        row = layout.row(align=True)
        icon = "PLAY" if props.get("variant") == "primary" else "NONE"
        op = row.operator("openui.trigger_action", text=scalar_text(props.get("label")), icon=icon)
        op.path = path
        op.prop = "action"
        if props.get("share") is not None:
            share = row.operator("openui.trigger_action", text="", icon="URL")
            share.path = path
            share.prop = "share"
        return

    if kind == "Form":
        box = layout.box()
        name = scalar_text(props.get("name"))
        box.label(text=name.upper(), icon="FILE_TEXT")
        col = box.column(align=False)
        for i, child in enumerate(as_list(props.get("children"))):
            if isinstance(child, Element):
                draw_element(col, child, runtime, child_path(path, "children", i), name)
            elif child is not None:
                col.label(text=scalar_text(child))
        return

    if kind == "Input":
        value_prop = props.get("value")
        target = value_prop.target if isinstance(value_prop, Binding) else None
        current = runtime.state_value(target) if target else props.get("value")
        text = scalar_text(current) or scalar_text(props.get("placeholder")) or scalar_text(props.get("name"))
        row = layout.row(align=True)
        row.label(text=scalar_text(props.get("name")))
        op = row.operator("openui.edit_input", text=text, icon="TEXT")
        op.path = path
        op.target = target or ""
        op.current_value = scalar_text(current)
        field_name = scalar_text(props.get("name") or element.statement_id or "")
        error = runtime.field_errors.get((form_name or "", field_name))
        if error:
            layout.label(text=error, icon="ERROR")
        return

    if kind == "Select":
        value_prop = props.get("value")
        target = value_prop.target if isinstance(value_prop, Binding) else None
        current = runtime.state_value(target) if target else props.get("value")
        label = scalar_text(current) or "Choose…"
        for item in as_list(props.get("items")):
            if isinstance(item, Element) and item.props.get("value") == current:
                label = scalar_text(item.props.get("label"))
                break
        row = layout.row(align=True)
        row.label(text=scalar_text(props.get("name")))
        op = row.operator("openui.select_input", text=label, icon="TRIA_DOWN")
        op.path = path
        op.target = target or ""
        return

    if kind == "SelectItem":
        layout.label(text=scalar_text(props.get("label") or props.get("value")))
        return

    if kind == "Table":
        columns = [c for c in as_list(props.get("columns")) if isinstance(c, Element)]
        if not columns:
            return
        box = layout.box()
        grid = box.grid_flow(columns=len(columns), even_columns=True, row_major=True, align=True)
        for col_el in columns:
            grid.label(text=scalar_text(col_el.props.get("label")), icon="SPREADSHEET")
        row_count = max((len(as_list(c.props.get("data"))) for c in columns), default=0)
        for row_index in range(row_count):
            for col_index, col_el in enumerate(columns):
                data = as_list(col_el.props.get("data"))
                value = data[row_index] if row_index < len(data) else ""
                if isinstance(value, Element):
                    draw_element(grid, value, runtime, f"{path}/columns/{col_index}/data/{row_index}", form_name)
                else:
                    grid.label(text=scalar_text(value))
        return

    draw_unknown(layout, element, path)


def draw_status(layout, runtime) -> None:
    errors = list(getattr(runtime.result, "errors", []) or []) + runtime.host_errors
    loading = runtime.query_loading_ids() if hasattr(runtime, "query_loading_ids") else []
    if loading:
        suffix = " (refreshing)" if runtime.query_refetching_ids() else ""
        layout.label(text=f"Loading data: {', '.join(loading)}{suffix}", icon="TIME")
    if runtime.streaming:
        errors = [err for err in errors if getattr(err, "code", None) != "no-root"]
        layout.label(text="Streaming OpenUI Lang…", icon="TIME")
    if errors:
        box = layout.box()
        box.label(text=f"{len(errors)} renderer/parser notice(s)", icon="ERROR")
        for err in errors[:3]:
            code = getattr(err, "code", None) or str(err)
            box.label(text=scalar_text(code))
    if runtime.events:
        box = layout.box()
        box.label(text="Host events", icon="EVENT_E")
        for event in runtime.events[-3:]:
            label = event.get("humanFriendlyMessage") or event.get("type") or "event"
            box.label(text=scalar_text(label))
