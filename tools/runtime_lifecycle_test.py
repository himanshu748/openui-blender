#!/usr/bin/env python3
"""Renderer lifecycle regression tests beyond the fixture suite.

Covers spec behavior the current public fixtures do not exercise: dependent
queries, indirect state dependencies, query cycles, and mutation argument
resolution through value statements.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "addon"))

from openui_blender.runtime import OpenUIRuntime  # noqa: E402

LIBRARY = json.loads((ROOT / "spec" / "fixtures" / "1.0" / "library.json").read_text(encoding="utf-8"))


def runtime_for(program: str, tools: dict[str, object]) -> OpenUIRuntime:
    runtime = OpenUIRuntime(LIBRARY)
    for name, result in tools.items():
        if callable(result):
            runtime.register_tool(name, result)
        else:
            runtime.register_tool(name, lambda _args, value=result: value)
    runtime.load_text(program)
    assert not runtime.result.errors, [str(error) for error in runtime.result.errors]
    return runtime


def test_dependent_queries_and_cascade() -> None:
    program = '''$status = "open"
root = Text("x")
base = Query("baseTool", {status: $status}, {value: 0})
derivedValue = base.value
dep = Query("depTool", {v: derivedValue}, {value: 0})
'''
    runtime = runtime_for(program, {
        "baseTool": lambda args: {"value": args["status"]},
        "depTool": lambda args: {"seen": args["v"]},
    })
    assert runtime.tool_calls == [
        {"tool": "baseTool", "args": {"status": "open"}},
        {"tool": "depTool", "args": {"v": "open"}},
    ], runtime.tool_calls

    runtime.set_state("$status", "closed")
    assert runtime.tool_calls[-2:] == [
        {"tool": "baseTool", "args": {"status": "closed"}},
        {"tool": "depTool", "args": {"v": "closed"}},
    ], runtime.tool_calls
    assert runtime.query_results["dep"] == {"seen": "closed"}


def test_indirect_state_dependency() -> None:
    program = '''$status = "open"
root = Text("x")
filterValue = $status + "!"
tickets = Query("list", {status: filterValue}, {})
'''
    runtime = runtime_for(program, {"list": lambda args: args})
    runtime.set_state("$status", "closed")
    assert runtime.tool_calls == [
        {"tool": "list", "args": {"status": "open!"}},
        {"tool": "list", "args": {"status": "closed!"}},
    ], runtime.tool_calls


def test_cycle_blocks_cycle_and_dependents() -> None:
    program = '''root = Text("x")
cyc1 = Query("cyc1Tool", {x: cyc2.value}, {})
cyc2 = Query("cyc2Tool", {x: cyc1.value}, {})
downstream = Query("downstreamTool", {x: cyc1.value}, {})
independent = Query("independentTool", {}, {})
'''
    runtime = runtime_for(program, {
        "cyc1Tool": {},
        "cyc2Tool": {},
        "downstreamTool": {},
        "independentTool": {"ok": True},
    })
    assert "cyc1" not in runtime.query_results
    assert "cyc2" not in runtime.query_results
    assert "downstream" not in runtime.query_results
    assert runtime.query_results["independent"] == {"ok": True}
    assert any(error.startswith("query-cycle:") for error in runtime.host_errors), runtime.host_errors


def test_failed_dependency_keeps_dependent_waiting() -> None:
    program = '''root = Text("x")
base = Query("missingTool", {}, {value: 0})
dep = Query("depTool", {x: base.value}, {})
'''
    runtime = runtime_for(program, {"depTool": {}})
    assert "base" not in runtime.query_results
    assert "dep" not in runtime.query_results
    assert not any(call["tool"] == "depTool" for call in runtime.tool_calls)


def test_mutation_args_resolve_value_statements() -> None:
    program = '''root = Stack([go])
base = Query("baseTool", {}, {value: 0})
derivedValue = base.value
save = Mutation("saveTool", {value: derivedValue})
go = Button("Go", @Run(save))
'''
    runtime = runtime_for(program, {"baseTool": {"value": 42}, "saveTool": lambda args: args})
    event = runtime.run_mutation("save")
    assert event["type"] == "mutation", event
    assert runtime.mutation_results["save"]["data"] == {"value": 42}, runtime.mutation_results


def test_refresh_interval_reruns_query() -> None:
    program = '''root = Text("x")
tick = Query("tick", {}, {}, 0.5)
'''
    count = {"n": 0}

    def tick(_args):
        count["n"] += 1
        return {"n": count["n"]}

    runtime = runtime_for(program, {"tick": tick})
    assert count["n"] == 1
    assert runtime.due_query_refreshes(time.monotonic() + 0.4) == []
    assert runtime.due_query_refreshes(time.monotonic() + 0.6) == ["tick"]
    events = runtime.run_due_refreshes(time.monotonic() + 0.6)
    assert events and events[0]["data"] == {"n": 2}, events


def main() -> None:
    test_dependent_queries_and_cascade()
    test_indirect_state_dependency()
    test_cycle_blocks_cycle_and_dependents()
    test_failed_dependency_keeps_dependent_waiting()
    test_mutation_args_resolve_value_statements()
    test_refresh_interval_reruns_query()
    print("OPUI_LIFECYCLE_OK")


if __name__ == "__main__":
    main()
