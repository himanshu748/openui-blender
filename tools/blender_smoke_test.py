"""Blender smoke test for the addon runtime.

Run with:
  blender -b --python tools/blender_smoke_test.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "addon"))

import bpy  # noqa: E402

import openui_blender  # noqa: E402
from openui_blender.studio import prepare_studio  # noqa: E402


def main() -> None:
    openui_blender.register()
    runtime = prepare_studio()
    program = (ROOT / "examples" / "lighting_director.oui").read_text(encoding="utf-8")
    runtime.load_text(program, chunk_size=11)

    assert not runtime.result.errors, [str(e) for e in runtime.result.errors]
    assert runtime.evaluated_root() is not None
    assert runtime.query_results["stats"]["lights"] == 3

    events = runtime.trigger_element_action("root/children/3/children/2/children/0")
    assert runtime.state_value("$energy") == 1150
    assert bpy.data.objects["OpenUI_Key"].data.energy == 1150
    assert events[-1]["type"] == "SetLightEnergy"

    runtime.set_state("$shot", "top")
    assert runtime.state_value("$shot") == "top"
    assert abs(bpy.data.objects["OpenUI_Camera"].location.z - 9.2) < 0.01

    event = runtime.run_mutation("snapshot")
    assert event["type"] == "mutation", event
    snapshot_path = Path(runtime.mutation_results["snapshot"]["data"]["path"])
    assert snapshot_path.exists(), snapshot_path
    snapshot_path.unlink()
    assert "CopyToClipboard" in runtime.action_handlers

    cached = runtime.run_mutation("cachedAsset")
    assert cached["type"] == "mutation", cached
    from openui_blender.monid_actions import generated_mesh_objects, process_completed_monid_imports

    assert process_completed_monid_imports(runtime)
    assert bpy.data.objects.get("OpenUI_GeneratedAsset") is not None
    assert len(generated_mesh_objects()) == 13

    repeated = runtime.run_mutation("cachedAsset")
    assert repeated["type"] == "mutation", repeated
    assert process_completed_monid_imports(runtime)
    assert len(generated_mesh_objects()) == 13

    runtime.action_handlers["ResetStudio"]({})
    assert not generated_mesh_objects()
    assert not [obj for obj in bpy.data.objects if obj.name.startswith("Robot")]

    after_reset = runtime.run_mutation("cachedAsset")
    assert after_reset["type"] == "mutation", after_reset
    assert process_completed_monid_imports(runtime)
    assert len(generated_mesh_objects()) == 13

    openui_blender.unregister()
    print("OPUI_SMOKE_OK")


if __name__ == "__main__":
    main()
