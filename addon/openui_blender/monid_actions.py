"""Monid-backed asset generation and import for the Blender demo scene."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

import bpy
from mathutils import Vector

from .monid_client import download_file, generate_tripo_text_model, generated_asset_payload

ASSET_KIND = "monid-generated-asset"
GENERATED_ROOT = "OpenUI_GeneratedAsset"
_PROCESSED_IMPORTS: set[str] = set()


def _asset_dir() -> Path:
    return Path(bpy.path.abspath("//")) / "monid_assets"


def _sample_asset_path() -> Path:
    return Path(__file__).with_name("monid_sample_asset.gltf")


def _sample_run_path() -> Path:
    return Path(__file__).with_name("monid_sample_run.json")


def _quality(value: Any) -> str:
    quality = str(value or "standard").lower()
    return quality if quality in {"fast", "standard", "detailed"} else "standard"


async def generate_monid_asset(args: dict[str, Any]) -> dict[str, Any]:
    """Generate one textured GLB through Monid/Tripo and download it.

    The runtime resolves this coroutine on a worker thread. It only performs
    network and file IO there; Blender object creation happens later in
    process_completed_monid_imports on Blender's UI thread.
    """
    prompt = str(args.get("prompt") or "").strip()
    if len(prompt) < 8:
        raise ValueError("Describe the asset in at least 8 characters.")
    quality = _quality(args.get("textureQuality") or args.get("texture_quality"))
    face_limit = int(args.get("faceLimit") or args.get("face_limit") or 50_000)
    digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:12]
    destination = _asset_dir() / f"monid_tripo_{digest}.glb"

    run = generate_tripo_text_model(
        prompt,
        texture_quality=quality,
        face_limit=face_limit,
        max_cost=float(args.get("maxCost") or 0.30),
    )
    payload = generated_asset_payload(run)
    download_file(payload["modelUrl"], destination)
    return {
        **payload,
        "kind": ASSET_KIND,
        "assetKey": f"live:{payload.get('runId') or digest}:{destination}",
        "prompt": prompt,
        "textureQuality": quality,
        "faceLimit": face_limit,
        "path": str(destination),
        "cached": False,
    }


def cached_monid_asset(_args: dict[str, Any]) -> dict[str, Any]:
    """Return a deterministic bundled asset for offline inspection.

    This does not pretend to be a live Monid call: the UI labels it as a cached
    replay, while the accompanying JSON records the shape of a real run receipt.
    """
    path = _sample_asset_path()
    receipt = {}
    try:
        receipt = json.loads(_sample_run_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    return {
        "kind": ASSET_KIND,
        "assetKey": f"cached:{path}:{uuid.uuid4().hex}",
        "prompt": receipt.get("prompt") or "a low-poly retro robot toy with brass details",
        "modelUrl": receipt.get("modelUrl") or "bundled-sample",
        "thumbnailUrl": receipt.get("thumbnailUrl"),
        "runId": receipt.get("runId") or "cached-sample",
        "cost": receipt.get("cost", 0.20),
        "provider": "tripo",
        "endpoint": "/text-to-model/h-series",
        "textureQuality": "standard",
        "path": str(path),
        "cached": True,
    }


def generated_mesh_objects() -> list[Any]:
    root_pointers = {obj.as_pointer() for obj in bpy.data.objects if obj.get("openui_generated_asset")}
    if not root_pointers:
        return []

    def underneath(obj) -> bool:
        current = obj.parent
        while current is not None:
            if current.as_pointer() in root_pointers:
                return True
            current = current.parent
        return False

    return [obj for obj in bpy.data.objects if obj.type == "MESH" and underneath(obj)]


def _world_bounds(objects) -> tuple[Vector, Vector]:
    points: list[Vector] = []
    for obj in objects:
        for corner in obj.bound_box:
            points.append(obj.matrix_world @ Vector(corner))
    if not points:
        return Vector((0, 0, 0)), Vector((1, 1, 1))
    mins = Vector((min(p.x for p in points), min(p.y for p in points), min(p.z for p in points)))
    maxs = Vector((max(p.x for p in points), max(p.y for p in points), max(p.z for p in points)))
    return mins, maxs


def _unique_name(base: str) -> str:
    if bpy.data.objects.get(base) is None:
        return base
    index = 2
    while bpy.data.objects.get(f"{base}.{index:03d}") is not None:
        index += 1
    return f"{base}.{index:03d}"


def remove_generated_assets() -> int:
    root_pointers = {obj.as_pointer() for obj in bpy.data.objects if obj.get("openui_generated_asset")}
    if not root_pointers:
        return 0
    to_delete = []
    for obj in list(bpy.data.objects):
        current = obj.parent
        generated = obj.as_pointer() in root_pointers
        while current is not None and not generated:
            if current.as_pointer() in root_pointers:
                generated = True
                break
            current = current.parent
        if generated:
            to_delete.append(obj)
    for obj in to_delete:
        bpy.data.objects.remove(obj, do_unlink=True)
    return len(to_delete)


def import_generated_asset(data: dict[str, Any]) -> tuple[str, str]:
    path = Path(str(data.get("path") or ""))
    if not path.exists():
        raise FileNotFoundError(f"Generated asset is missing: {path}")

    before_names = {obj.name for obj in bpy.data.objects}
    bpy.ops.import_scene.gltf(filepath=str(path))
    imported = [obj for obj in bpy.data.objects if obj.name not in before_names]
    meshes = [obj for obj in imported if obj.type == "MESH"]
    if not meshes:
        raise RuntimeError("The generated file did not contain mesh objects.")

    remove_generated_assets()

    root = bpy.data.objects.new(_unique_name(GENERATED_ROOT), None)
    root["openui_generated_asset"] = True
    bpy.context.collection.objects.link(root)
    imported_pointers = {obj.as_pointer() for obj in imported}
    top_level = [obj for obj in imported if obj.parent is None or obj.parent.as_pointer() not in imported_pointers]
    for obj in top_level:
        obj.parent = root

    mins, maxs = _world_bounds(meshes)
    dimensions = maxs - mins
    longest = max(dimensions.x, dimensions.y, dimensions.z, 0.001)
    scale = min(1.8 / longest, 4.0)
    center_x = (mins.x + maxs.x) / 2
    center_y = (mins.y + maxs.y) / 2
    root.scale = (scale, scale, scale)
    root.location = (-center_x * scale, -center_y * scale, 0.05 - mins.z * scale)

    product = bpy.data.objects.get("OpenUI_Product")
    if product is not None:
        product.hide_viewport = True
        product.hide_render = True

    return f"Imported {len(meshes)} generated mesh object{'s' if len(meshes) != 1 else ''}", root.name


def process_completed_monid_imports(runtime) -> bool:
    """Import completed Monid downloads on Blender's main thread."""
    changed = False
    for result in list(runtime.mutation_results.values()):
        if result.get("status") != "success":
            continue
        data = result.get("data")
        if not isinstance(data, dict) or data.get("kind") != ASSET_KIND:
            continue
        key = str(data.get("assetKey") or data.get("path") or id(data))
        if key in _PROCESSED_IMPORTS:
            continue
        try:
            data["importMessage"], data["objectName"] = import_generated_asset(data)
            data["imported"] = True
            data.pop("importError", None)
        except Exception as exc:
            data["imported"] = False
            data["importError"] = str(exc)
            runtime.host_errors.append(f"Monid asset import failed: {exc}")
        _PROCESSED_IMPORTS.add(key)
        changed = True
    if changed:
        runtime.run_query("stats", force=True)
    return changed


def register_monid_tools(runtime) -> None:
    runtime.register_tool("monidGenerateAsset", generate_monid_asset)
    runtime.register_tool("monidCachedAsset", cached_monid_asset)
