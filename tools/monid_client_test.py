#!/usr/bin/env python3
"""Offline regression tests for the Monid client and demo program wiring."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "addon"))

from openui_blender.monid_client import (  # noqa: E402
    MonidAPIError,
    MonidConfigError,
    generated_asset_payload,
    generate_tripo_text_model,
    run_endpoint,
)
from openui_blender.runtime import make_runtime  # noqa: E402


def completed(output=None, run_id="run-1"):
    return {
        "runId": run_id,
        "provider": "tripo",
        "endpoint": "/text-to-model/h-series",
        "status": "COMPLETED",
        "output": output if output is not None else {"model_url": "https://example.test/model.glb"},
        "providerResponse": {"httpStatus": 200},
        "billing": {"actualCost": {"value": 200000, "unit": "MICRO_DOLLAR", "currency": "USD"}},
    }


def test_sync_run() -> None:
    calls = []

    def transport(method, url, payload, key, timeout):
        calls.append((method, url, payload, key))
        return 200, completed()

    result = run_endpoint(
        "tripo",
        "/text-to-model/h-series",
        {"prompt": "robot"},
        api_key="key",
        max_cost=0.3,
        transport=transport,
    )
    assert result["status"] == "COMPLETED"
    assert calls[0][2]["maxCost"] == 0.3
    assert calls[0][2]["input"]["prompt"] == "robot"


def test_async_run_polls_until_complete() -> None:
    calls = []

    def transport(method, url, payload, key, timeout):
        calls.append((method, url))
        if method == "POST":
            return 202, {"runId": "run-9", "status": "RUNNING"}
        return 200, completed(run_id="run-9")

    sleeps = []
    result = run_endpoint("tripo", "/x", {}, api_key="key", transport=transport, sleeper=sleeps.append, poll_interval=0.01)
    assert result["runId"] == "run-9"
    assert calls == [("POST", "https://api.monid.ai/v1/run"), ("GET", "https://api.monid.ai/v1/runs/run-9")]
    assert sleeps == [0.01]


def test_missing_key_is_actionable() -> None:
    try:
        run_endpoint("tripo", "/x", {}, api_key="", transport=lambda *args: (200, {}))
    except MonidConfigError as exc:
        assert "MONID_API_KEY" in str(exc)
    else:
        raise AssertionError("missing key did not fail")


def test_rate_limit_is_actionable() -> None:
    def transport(method, url, payload, key, timeout):
        return 429, {"message": "slow down"}

    try:
        run_endpoint("tripo", "/x", {}, api_key="key", transport=transport)
    except MonidAPIError as exc:
        assert "rate limit" in str(exc)
    else:
        raise AssertionError("429 did not fail")


def test_payload_normalization() -> None:
    payload = generated_asset_payload(completed({"model_url": "https://example.test/model.glb", "rendered_image_url": "https://example.test/preview.png"}))
    assert payload["modelUrl"] == "https://example.test/model.glb"
    assert payload["thumbnailUrl"] == "https://example.test/preview.png"
    assert payload["cost"] == 0.2
    assert payload["runId"] == "run-1"


def test_tripo_input_shape() -> None:
    seen = {}

    def transport(method, url, payload, key, timeout):
        seen.update(payload["input"])
        return 200, completed()

    generate_tripo_text_model("a brass robot", texture_quality="fast", face_limit=1234, api_key="key", transport=transport)
    assert seen["prompt"] == "a brass robot"
    assert seen["model"] == "v3.1-20260211"
    assert seen["texture"] is True
    assert seen["pbr"] is True
    assert seen["texture_quality"] == "fast"
    assert seen["face_limit"] == 1234


def test_cached_sample_asset_is_well_formed() -> None:
    import base64
    import json

    sample = json.loads((ROOT / "addon" / "openui_blender" / "monid_sample_asset.gltf").read_text(encoding="utf-8"))
    assert sample["asset"]["version"] == "2.0"
    uri = sample["buffers"][0]["uri"]
    blob = base64.b64decode(uri.split(",", 1)[1])
    assert len(blob) == sample["buffers"][0]["byteLength"]
    assert len(blob) >= max(view["byteOffset"] + view["byteLength"] for view in sample["bufferViews"])
    receipt = json.loads((ROOT / "addon" / "openui_blender" / "monid_sample_run.json").read_text(encoding="utf-8"))
    assert receipt["provider"] == "tripo"
    assert receipt["endpoint"] == "/text-to-model/h-series"
    assert "monid_live" not in json.dumps(receipt)


def test_import_generated_asset_with_fake_blender() -> None:
    import importlib
    import types

    class Vector:
        def __init__(self, values):
            self.x, self.y, self.z = values

        def __sub__(self, other):
            return Vector((self.x - other.x, self.y - other.y, self.z - other.z))

    class IdentityMatrix:
        def __matmul__(self, vector):
            return vector

    class FakeObject:
        def __init__(self, name, object_type="MESH"):
            self.name = name
            self.type = object_type
            self.parent = None
            self.bound_box = [(-1, -1, -1), (1, 1, 1)]
            self.matrix_world = IdentityMatrix()
            self.props = {}
            self.hide_viewport = False
            self.hide_render = False

        def as_pointer(self):
            return id(self)

        def get(self, key, default=None):
            return self.props.get(key, default)

        def __setitem__(self, key, value):
            self.props[key] = value

    class Objects(list):
        def get(self, name):
            return next((obj for obj in self if obj.name == name), None)

        def remove(self, obj, do_unlink=True):
            if obj in self:
                super().remove(obj)

        def new(self, name, _data):
            obj = FakeObject(name, "EMPTY")
            self.append(obj)
            return obj

    class Ops:
        def __init__(self, bpy_module):
            self.bpy_module = bpy_module

        def import_scene(self):
            raise AssertionError("unexpected access")

    bpy = types.ModuleType("bpy")
    objects = Objects()
    product = FakeObject("OpenUI_Product")
    objects.append(product)

    class GltfImporter:
        def __init__(self):
            self.count = 0

        def __call__(self, filepath):
            self.count += 1
            for index in range(2):
                objects.append(FakeObject(f"Imported{self.count}_{index}"))

    bpy.data = types.SimpleNamespace(objects=objects)
    bpy.ops = types.SimpleNamespace(import_scene=types.SimpleNamespace(gltf=GltfImporter()))
    bpy.context = types.SimpleNamespace(collection=types.SimpleNamespace(objects=types.SimpleNamespace(link=lambda obj: None)))
    bpy.path = types.SimpleNamespace(abspath=lambda value: str(ROOT))
    mathutils = types.ModuleType("mathutils")
    mathutils.Vector = Vector
    old_bpy = sys.modules.get("bpy")
    old_mathutils = sys.modules.get("mathutils")
    sys.modules["bpy"] = bpy
    sys.modules["mathutils"] = mathutils
    try:
        import openui_blender.monid_actions as monid_actions

        monid_actions = importlib.reload(monid_actions)
        first_replay = monid_actions.cached_monid_asset({})
        second_replay = monid_actions.cached_monid_asset({})
        assert first_replay["assetKey"] != second_replay["assetKey"]
        message, root_name = monid_actions.import_generated_asset({"path": str(ROOT / "addon" / "openui_blender" / "monid_sample_asset.gltf")})
        assert message == "Imported 2 generated mesh objects"
        root = objects.get(root_name)
        assert root is not None and root.props["openui_generated_asset"] is True
        assert len(monid_actions.generated_mesh_objects()) == 2
        assert product.hide_viewport is True and product.hide_render is True
        first_meshes = list(monid_actions.generated_mesh_objects())
        monid_actions.import_generated_asset({"path": str(ROOT / "addon" / "openui_blender" / "monid_sample_asset.gltf")})
        assert len(monid_actions.generated_mesh_objects()) == 2
        assert all(mesh not in objects for mesh in first_meshes)
    finally:
        if old_bpy is None:
            sys.modules.pop("bpy", None)
        else:
            sys.modules["bpy"] = old_bpy
        if old_mathutils is None:
            sys.modules.pop("mathutils", None)
        else:
            sys.modules["mathutils"] = old_mathutils
        sys.modules.pop("openui_blender.monid_actions", None)


def test_demo_program_wires_monid_mutations() -> None:
    runtime = make_runtime()
    runtime.register_tool("sceneStats", lambda _args: {"objects": 1, "lights": 2, "triangles": 3})
    runtime.register_tool("saveSnapshot", lambda _args: {})
    runtime.register_tool("monidGenerateAsset", lambda args: {"kind": "test", "args": args})
    runtime.register_tool("monidCachedAsset", lambda _args: {"kind": "test", "cached": True})
    text = (ROOT / "addon" / "openui_blender" / "demo_program.oui").read_text(encoding="utf-8")
    assert "cachedAsset.data.importError" in text
    runtime.load_text(text, chunk_size=17)
    assert not runtime.error_objects()
    assert not runtime.host_errors

    runtime.set_state("$assetPrompt", "a copper microscope")
    runtime.set_state("$assetQuality", "fast")
    event = runtime.run_mutation("generateAsset")
    assert event["type"] == "mutation"
    args = event["result"]["data"]["args"]
    assert args["prompt"] == "a copper microscope"
    assert args["textureQuality"] == "fast"
    assert args["faceLimit"] == 50000

    cached = runtime.run_mutation("cachedAsset")
    assert cached["type"] == "mutation"
    assert cached["result"]["data"]["cached"] is True


def main() -> int:
    tests = [
        test_sync_run,
        test_async_run_polls_until_complete,
        test_missing_key_is_actionable,
        test_rate_limit_is_actionable,
        test_payload_normalization,
        test_tripo_input_shape,
        test_cached_sample_asset_is_well_formed,
        test_import_generated_asset_with_fake_blender,
        test_demo_program_wires_monid_mutations,
    ]
    failures = []
    for test in tests:
        try:
            test()
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{test.__name__}: {type(exc).__name__}: {exc}")
    print(f"passed {len(tests) - len(failures)}/{len(tests)}")
    for failure in failures:
        print(failure)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
