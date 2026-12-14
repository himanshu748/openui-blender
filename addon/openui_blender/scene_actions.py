"""Blender-native host actions for the OpenUI studio demo.

These are deliberately ordinary bpy code: OpenUI supplies the interface tree and
action events, while the host application keeps control of the scene.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from mathutils import Vector

import bpy


def hex_color(value: str) -> tuple[float, float, float]:
    text = (value or "").strip().lstrip("#")
    if len(text) != 6:
        return (1.0, 1.0, 1.0)
    try:
        return tuple(int(text[i : i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return (1.0, 1.0, 1.0)


def point_at(obj, target=(0, 0, 0.8)) -> None:
    direction = Vector(target) - obj.location
    obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()


def material(name: str, color, metallic=0.0, roughness=0.45, emission=None):
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        bsdf.inputs["Base Color"].default_value = (*color, 1.0)
        bsdf.inputs["Metallic"].default_value = metallic
        bsdf.inputs["Roughness"].default_value = roughness
        emission_color = bsdf.inputs.get("Emission Color") or bsdf.inputs.get("Emission")
        if emission is not None and emission_color is not None:
            emission_color.default_value = (*emission, 1.0)
            strength = bsdf.inputs.get("Emission Strength")
            if strength is not None:
                strength.default_value = 1.8
    return mat


def ensure_studio() -> None:
    """Create the demo scene once; safe to call on every panel redraw."""
    if bpy.data.objects.get("OpenUI_Product") and bpy.data.objects.get("OpenUI_Camera"):
        return

    for obj in list(bpy.data.objects):
        if obj.name.startswith("OpenUI_") or obj.name in {"Cube", "Camera", "Light"}:
            bpy.data.objects.remove(obj, do_unlink=True)

    scene = bpy.context.scene
    scene.render.engine = "BLENDER_EEVEE_NEXT"
    scene.render.resolution_x = 640
    scene.render.resolution_y = 400
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    if hasattr(scene, "eevee") and hasattr(scene.eevee, "taa_render_samples"):
        scene.eevee.taa_render_samples = 8
    scene.world.color = (0.015, 0.015, 0.02)

    clay = material("OpenUI_Clay", (0.34, 0.42, 0.78), metallic=0.05, roughness=0.28)
    material("OpenUI_Metal", (0.5, 0.55, 0.62), metallic=0.9, roughness=0.18)
    glass = material("OpenUI_Glass", (0.22, 0.5, 0.9), metallic=0.1, roughness=0.08)
    if hasattr(glass, "surface_render_method"):
        glass.surface_render_method = "DITHERED"
    material("OpenUI_Ember", (0.8, 0.16, 0.04), metallic=0.0, roughness=0.32, emission=(1.0, 0.06, 0.01))
    material("OpenUI_Floor", (0.025, 0.03, 0.045), metallic=0.15, roughness=0.22)

    bpy.ops.mesh.primitive_plane_add(size=18, location=(0, 0, 0))
    floor = bpy.context.object
    floor.name = "OpenUI_Floor"
    floor.data.materials.append(bpy.data.materials["OpenUI_Floor"])

    bpy.ops.mesh.primitive_monkey_add(location=(0, 0, 1.25))
    product = bpy.context.object
    product.name = "OpenUI_Product"
    product.scale = (1.15, 1.15, 1.15)
    product.data.materials.append(clay)

    def light(name, location, energy, color, size=4.0):
        data = bpy.data.lights.new(name=name, type="AREA")
        data.energy = energy
        data.color = color
        data.shape = "DISK"
        data.size = size
        obj = bpy.data.objects.new(name, data)
        bpy.context.collection.objects.link(obj)
        obj.location = location
        point_at(obj)
        return obj

    light("OpenUI_Key", (-4.2, -3.6, 5.8), 760, hex_color("dce9ff"), 4.5)
    light("OpenUI_Fill", (4.3, -2.2, 3.4), 520, hex_color("ffd7a8"), 3.8)
    light("OpenUI_Rim", (0.5, 3.7, 4.8), 900, hex_color("8fb7ff"), 3.0)

    camera_data = bpy.data.cameras.new("OpenUI_Camera")
    camera = bpy.data.objects.new("OpenUI_Camera", camera_data)
    bpy.context.collection.objects.link(camera)
    camera.location = (5.0, -7.2, 3.8)
    camera.data.lens = 58
    point_at(camera)
    scene.camera = camera


def reset_studio() -> str:
    try:
        from .monid_actions import remove_generated_assets

        remove_generated_assets()
    except Exception:
        pass
    for obj in list(bpy.data.objects):
        if obj.name.startswith("OpenUI_"):
            bpy.data.objects.remove(obj, do_unlink=True)
    ensure_studio()
    return "Studio reset"


def find_light(name: str):
    normalized = (name or "").lower().replace("openui_", "")
    for obj in bpy.data.objects:
        if obj.type == "LIGHT" and normalized in obj.name.lower():
            return obj
    return bpy.data.objects.get("OpenUI_Key")


def set_light_energy(params) -> str:
    light = find_light(str(params.get("name", "key")))
    energy = float(params.get("energy") or 0)
    if light:
        light.data.energy = max(0.0, energy)
        return f"{light.name.replace('OpenUI_', '')} light set to {light.data.energy:.0f} W"
    return "Light not found"


def set_light_color(params) -> str:
    light = find_light(str(params.get("name", "key")))
    if light:
        light.data.color = hex_color(str(params.get("color", "ffffff")))
        return f"{light.name.replace('OpenUI_', '')} light color updated"
    return "Light not found"


def set_camera_view(params) -> str:
    camera = bpy.data.objects.get("OpenUI_Camera")
    if not camera:
        return "Camera not found"
    view = str(params.get("view", "three-quarter"))
    positions = {
        "front": ((0, -8.2, 2.1), 62),
        "three-quarter": ((5.0, -7.2, 3.8), 58),
        "top": ((0, -1.1, 9.2), 48),
        "close-up": ((2.1, -3.4, 2.2), 72),
    }
    location, lens = positions.get(view, positions["three-quarter"])
    camera.location = location
    camera.data.lens = lens
    point_at(camera)
    return f"Camera moved to {view}"


def add_object(params) -> str:
    kind = str(params.get("kind", "cube"))
    location = (1.9, 0.7, 0.8)
    if kind == "sphere":
        bpy.ops.mesh.primitive_uv_sphere_add(segments=48, ring_count=24, location=location)
    elif kind == "cylinder":
        bpy.ops.mesh.primitive_cylinder_add(vertices=64, location=location)
    elif kind == "torus":
        bpy.ops.mesh.primitive_torus_add(major_radius=0.65, minor_radius=0.22, location=location)
    elif kind == "monkey":
        bpy.ops.mesh.primitive_monkey_add(location=location)
    else:
        bpy.ops.mesh.primitive_cube_add(location=location)
    obj = bpy.context.object
    obj.name = f"OpenUI_Added_{kind.title()}"
    obj.data.materials.append(bpy.data.materials.get("OpenUI_Ember") or material("OpenUI_Ember", (0.8, 0.16, 0.04)))
    return f"Added {kind}"


def set_object_material(params) -> str:
    preset = str(params.get("preset", "clay")).title()
    mat = bpy.data.materials.get(f"OpenUI_{preset}")
    if mat is None:
        return f"Unknown material preset: {preset}"

    try:
        from .monid_actions import generated_mesh_objects

        targets = generated_mesh_objects()
    except Exception:
        targets = []
    if not targets:
        obj = bpy.data.objects.get("OpenUI_Product")
        if not obj:
            return "Product object not found"
        targets = [obj]
    for obj in targets:
        obj.data.materials.clear()
        obj.data.materials.append(mat)
    target_name = "generated asset" if len(targets) != 1 or targets[0].name != "OpenUI_Product" else "product"
    return f"Applied {preset.lower()} material to {target_name}"


def render_still(_params) -> str:
    scene = bpy.context.scene
    scene.render.filepath = "//openui_studio_render.png"

    def deferred_render():
        bpy.ops.render.render(write_still=True)
        return None

    bpy.app.timers.register(deferred_render, first_interval=0.01)
    return "Rendering openui_studio_render.png"


def copy_to_clipboard(params) -> str:
    text = str(params.get("text", ""))
    wm = bpy.context.window_manager
    if wm is not None and text:
        wm.clipboard = text
        return "Copied studio brief"
    return "Clipboard unavailable"


def save_snapshot(args):
    stats = scene_stats({})
    payload = {
        "shot": args.get("shot"),
        "finish": args.get("finish"),
        "notes": args.get("notes"),
        "stats": stats,
    }
    path = Path(bpy.path.abspath("//openui_scene_snapshot.json"))
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return {"path": str(path), "objects": stats["objects"], "lights": stats["lights"]}


def scene_stats(_args):
    objects = [o for o in bpy.data.objects if o.type == "MESH"]
    lights = [o for o in bpy.data.objects if o.type == "LIGHT"]
    triangles = sum(len(o.data.polygons) for o in objects)
    return {"objects": len(objects), "lights": len(lights), "triangles": triangles}


def register_scene_actions(runtime) -> None:
    def refresh_stats(handler):
        def inner(params):
            message = handler(params)
            runtime.run_query("stats")
            return message

        return inner

    runtime.register_action("SetLightEnergy", set_light_energy)
    runtime.register_action("SetLightColor", set_light_color)
    runtime.register_action("SetCameraView", set_camera_view)
    runtime.register_action("AddObject", refresh_stats(add_object))
    runtime.register_action("SetObjectMaterial", set_object_material)
    runtime.register_action("RenderStill", render_still)
    runtime.register_action("CopyToClipboard", copy_to_clipboard)
    runtime.register_action("ResetStudio", refresh_stats(lambda _params: reset_studio()))
    runtime.register_tool("sceneStats", scene_stats)
    runtime.register_tool("saveSnapshot", save_snapshot)
    try:
        from .monid_actions import register_monid_tools

        register_monid_tools(runtime)
    except Exception as exc:
        runtime.host_errors.append(f"Monid tools unavailable: {exc}")
    runtime.register_state_listener("$shot", lambda value: set_camera_view({"view": value}))
