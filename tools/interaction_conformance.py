#!/usr/bin/env python3
"""Run OpenUI level-2 interaction fixtures against the Blender host runtime.

This does not draw UI; it simulates the renderer contract (clicks and typing) using
statement ids, which is exactly what the fixture format describes.
"""

from __future__ import annotations

import json
import sys
import webbrowser
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "addon"))

from openui_blender.runtime import OpenUIRuntime, find_by_statement_id  # noqa: E402
from openui_blender.vendor.genui.lang.values import ActionPlan  # noqa: E402


def same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and a == b
    if isinstance(a, list) or isinstance(b, list):
        return isinstance(a, list) and isinstance(b, list) and len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) or isinstance(b, dict):
        return isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    return a == b


def event_matches(expected: dict[str, Any], actual: dict[str, Any]) -> bool:
    for key, value in expected.items():
        if key == "formName" and value is None:
            if actual.get("formName") is not None:
                return False
            continue
        if key not in actual or not same(value, actual[key]):
            return False
    return True


def events_match(expected: list[dict[str, Any]], actual: list[dict[str, Any]]) -> bool:
    return len(expected) == len(actual) and all(event_matches(e, a) for e, a in zip(expected, actual))


def dedupe_calls(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for call in calls:
        if not out or not same(call, out[-1]):
            out.append(call)
    return out


def click(runtime: OpenUIRuntime, statement_id: str) -> list[dict[str, Any]]:
    element = find_by_statement_id(runtime.evaluated_root(), statement_id)
    if element is None:
        runtime.host_errors.append(f"click target not found: {statement_id}")
        return []
    plan = element.props.get("action")
    if plan is None:
        plan = ActionPlan([{"type": "continue_conversation", "message": str(element.props.get("label") or statement_id)}])
    return runtime.run_action_plan(plan, element)


def run_case(case: Path) -> list[str]:
    fixture_root = case.parents[1]
    library = json.loads((fixture_root / "library.json").read_text(encoding="utf-8"))
    interaction_doc = json.loads((case / "interactions.json").read_text(encoding="utf-8"))
    program = (case / "input.oui").read_text(encoding="utf-8")

    tool_results: dict[str, Any] = {}
    for interaction in interaction_doc["interactions"]:
        if "tool" in interaction:
            tool_results[interaction["tool"]] = interaction.get("result")

    functions = {"Upper": lambda args: str(args.get("text") or "").upper()}
    runtime = OpenUIRuntime(library, functions=functions)

    def make_tool(name):
        return lambda _args: tool_results.get(name)

    for name in tool_results:
        runtime.register_tool(name, make_tool(name))

    runtime.load_text(program)

    for interaction in interaction_doc["interactions"]:
        if "click" in interaction:
            click(runtime, interaction["click"])
        elif "type" in interaction:
            target, text = interaction["type"]
            runtime.type_input(target, text)
        elif "tool" in interaction:
            # Already registered before mounting; later updates affect subsequent runs.
            tool_results[interaction["tool"]] = interaction.get("result")

    expected = interaction_doc.get("expected", {})
    diffs: list[str] = []
    if "events" in expected and not events_match(expected["events"], runtime.events):
        diffs.append(f"events: expected {json.dumps(expected['events'])}, got {json.dumps(runtime.events, default=str)}")
    for name, value in expected.get("state", {}).items():
        if not same(value, runtime.state_value(name)):
            diffs.append(f"state {name}: expected {json.dumps(value)}, got {json.dumps(runtime.state_value(name))}")
    if "toolCalls" in expected:
        actual_calls = dedupe_calls(runtime.tool_calls)
        if not same(expected["toolCalls"], actual_calls):
            diffs.append(f"toolCalls: expected {json.dumps(expected['toolCalls'])}, got {json.dumps(actual_calls)}")
    return diffs


def main() -> int:
    webbrowser.open = lambda _url: True  # type: ignore[assignment]
    fixtures = ROOT / "spec" / "fixtures" / "1.0"
    cases = sorted(path.parent for path in fixtures.glob("*/*/interactions.json"))
    failures: dict[str, list[str]] = {}
    for case in cases:
        case_id = f"{case.parent.name}/{case.name}"
        try:
            diffs = run_case(case)
        except Exception as exc:  # noqa: BLE001
            diffs = [f"exception {type(exc).__name__}: {exc}"]
        if diffs:
            failures[case_id] = diffs

    print(json.dumps({"passed": len(cases) - len(failures), "failed": len(failures), "total": len(cases)}, indent=2))
    for case_id, diffs in failures.items():
        print(f"\n{case_id}")
        for diff in diffs[:3]:
            print(f"  {diff}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
