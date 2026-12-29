#!/usr/bin/env python3
"""Renderer lifecycle regression tests beyond the fixture suite.

Covers spec behavior the current public fixtures do not exercise: dependent
queries, indirect state dependencies, query cycles, and mutation argument
resolution through value statements.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "addon"))

from openui_blender.runtime import OpenUIRuntime, walk_elements  # noqa: E402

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
    cycle_errors = [error for error in runtime.error_objects() if error["code"] == "query-cycle"]
    assert {error["statementId"] for error in cycle_errors} == {"cyc1", "cyc2"}, cycle_errors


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


def test_async_queries_dependents_and_loading_snapshot() -> None:
    program = '''$status = "open"
root = Text("x")
base = Query("baseTool", {status: $status}, {value: 0})
dep = Query("depTool", {v: base.value}, {value: 0})
'''

    async def base_tool(args):
        await asyncio.sleep(0.005)
        return {"value": args["status"]}

    async def dep_tool(args):
        await asyncio.sleep(0.005)
        return {"seen": args["v"]}

    runtime = runtime_for(program, {"baseTool": base_tool, "depTool": dep_tool})
    assert runtime.query_results == {}
    assert runtime.query_snapshot()["__openui_loading"] == ["base"]
    runtime.wait_for_async_tools()
    assert runtime.query_results["base"] == {"value": "open"}
    assert runtime.query_results["dep"] == {"seen": "open"}
    assert runtime.query_snapshot()["__openui_loading"] == []

    runtime.set_state("$status", "closed")
    snapshot = runtime.query_snapshot()
    assert snapshot["__openui_loading"] == ["base"]
    assert snapshot["__openui_refetching"] == ["base"]
    assert snapshot["base"] == {"value": "open"}  # previous result stays visible
    runtime.wait_for_async_tools()
    assert runtime.query_results["base"] == {"value": "closed"}
    assert runtime.query_results["dep"] == {"seen": "closed"}


def test_async_stale_query_result_is_discarded() -> None:
    program = '''$status = "open"
root = Text("x")
base = Query("baseTool", {status: $status}, {value: 0})
'''

    async def base_tool(args):
        await asyncio.sleep(0.06 if args["status"] == "open" else 0.002)
        return {"value": args["status"]}

    runtime = runtime_for(program, {"baseTool": base_tool})
    runtime.set_state("$status", "closed")
    runtime.wait_for_async_tools()
    assert runtime.query_results["base"] == {"value": "closed"}
    time.sleep(0.07)
    runtime.poll_async_tools()
    assert runtime.query_results["base"] == {"value": "closed"}


def test_async_mutation_awaits_and_continues_action_plan() -> None:
    program = '''root = Stack([create])
newTicket = Mutation("createTicket", {title: "x"})
create = Button("Create", Action([@Run(newTicket), @ToAssistant("Created")]))
'''

    async def create_ticket(args):
        await asyncio.sleep(0.005)
        return {"ok": True, "args": args}

    runtime = runtime_for(program, {"createTicket": create_ticket})
    button = next(element for element in walk_elements(runtime.evaluated_root()) if element.type_name == "Button")
    emitted = runtime.run_action_plan(button.props["action"], button)
    assert emitted[0]["type"] == "mutation-pending", emitted
    assert runtime.events == []
    runtime.wait_for_async_tools()
    assert runtime.mutation_results["newTicket"]["status"] == "success"
    assert [event["type"] for event in runtime.events] == ["continue_conversation"], runtime.events


def test_async_mutation_continuation_keeps_form_scope() -> None:
    program = '''$notes = "draft"
root = Form("ticket", [field, create])
field = Input("notes", "Notes", $notes)
newTicket = Mutation("createTicket", {})
create = Button("Create", Action([@Run(newTicket), @ToAssistant("Created")]))
'''

    async def create_ticket(_args):
        await asyncio.sleep(0.002)
        return {"ok": True}

    runtime = runtime_for(program, {"createTicket": create_ticket})
    runtime.type_input("field", "updated")
    button = next(element for element in walk_elements(runtime.evaluated_root()) if element.type_name == "Button")
    runtime.run_action_plan(button.props["action"], button)
    runtime.wait_for_async_tools()
    event = runtime.events[-1]
    assert event["formName"] == "ticket", event
    assert event["formState"]["ticket"]["notes"]["value"] == "updated", event


def test_failed_async_mutation_stops_action_plan() -> None:
    program = '''root = Stack([create])
newTicket = Mutation("createTicket", {})
create = Button("Create", Action([@Run(newTicket), @ToAssistant("Created")]))
'''

    async def create_ticket(_args):
        await asyncio.sleep(0.002)
        raise RuntimeError("write failed")

    runtime = runtime_for(program, {"createTicket": create_ticket})
    button = next(element for element in walk_elements(runtime.evaluated_root()) if element.type_name == "Button")
    runtime.run_action_plan(button.props["action"], button)
    runtime.wait_for_async_tools()
    assert runtime.mutation_results["newTicket"]["status"] == "error"
    assert runtime.events == []
    assert runtime.query_snapshot()["__openui_errors"][0]["code"] == "tool-error"


def test_form_scopes_match_lineage() -> None:
    program = """root = Stack([outside, left, right])
outside = Input("outside", "Outside", "")
left = Form("left", [shared, nested])
nested = Form("inner", [inside])
inside = Input("inside", "Inside", "")
right = Form("right", [other, shared])
other = Input("other", "Other", "")
shared = Input("shared", "Shared", "")
"""
    runtime = runtime_for(program, {})
    for scope in ("", "left", "inner", "right", "unknown"):
        expected = [
            item for item in walk_elements(runtime.evaluated_root())
            if item.type_name == "Input" and runtime.form_scope_for(item) == scope
        ]
        assert runtime.input_elements_for_scope(scope) == expected, scope


def test_form_validation_blocks_and_recovers_submit() -> None:
    program = '''$notes = ""
root = Form("ticket", [field, send])
field = Input("notes", "Notes", $notes, { required: true, minLength: 3 })
send = Button("Send", @ToAssistant("send"))
'''
    runtime = runtime_for(program, {})
    button = next(element for element in walk_elements(runtime.evaluated_root()) if element.type_name == "Button")
    emitted = runtime.run_action_plan(button.props["action"], button)
    assert emitted[0]["type"] == "validation-error", emitted
    assert runtime.events == []
    assert runtime.field_errors[("ticket", "notes")] == "This field is required"

    assert runtime.type_input("field", "hello")
    assert ("ticket", "notes") not in runtime.field_errors
    emitted = runtime.run_action_plan(button.props["action"], button)
    assert emitted[0]["type"] == "continue_conversation", emitted
    assert runtime.events[-1]["formState"]["ticket"]["notes"]["value"] == "hello"


def test_error_listener_emits_changes_and_recovery_once() -> None:
    runtime = OpenUIRuntime(LIBRARY)
    emissions: list[list[dict[str, object]]] = []
    runtime.register_error_listener(emissions.append)
    runtime.load_text('root = Text("x")\nq = Query("missingTool", {}, {})\n')
    assert len(emissions) == 1, emissions
    assert emissions[0][0]["code"] == "tool-not-found"

    runtime.emit_errors_if_changed()
    assert len(emissions) == 1  # unchanged lists are never re-emitted
    runtime.feed('root = Text("recovered")\n')
    assert len(emissions) == 2
    assert emissions[1] == []
    runtime.end()
    assert len(emissions) == 2


def test_edit_patch_merges_and_preserves_state_store() -> None:
    runtime = runtime_for('$x = "a"\nroot = Stack([old])\nold = Text("Old")\n', {})
    runtime.set_state("$x", "user")
    runtime.apply_patch('root = Stack([new])\nnew = Text("New")\n$x = null\n')
    assert runtime.state_value("$x") == "user"
    assert "old" not in runtime.received_text
    root = runtime.evaluated_root()
    assert root is not None and root.props["children"][0].props["text"] == "New"

    default_state = runtime_for('root = Stack([a])\n$x = 1\na = Text("A")\n', {})
    default_state.apply_patch("$x = null\n")
    assert default_state.state_value("$x") == 1  # deleting the declaration never deletes the store key


def main() -> None:
    test_dependent_queries_and_cascade()
    test_indirect_state_dependency()
    test_cycle_blocks_cycle_and_dependents()
    test_failed_dependency_keeps_dependent_waiting()
    test_mutation_args_resolve_value_statements()
    test_refresh_interval_reruns_query()
    test_async_queries_dependents_and_loading_snapshot()
    test_async_stale_query_result_is_discarded()
    test_async_mutation_awaits_and_continues_action_plan()
    test_async_mutation_continuation_keeps_form_scope()
    test_failed_async_mutation_stops_action_plan()
    test_form_scopes_match_lineage()
    test_form_validation_blocks_and_recovers_submit()
    test_error_listener_emits_changes_and_recovery_once()
    test_edit_patch_merges_and_preserves_state_store()
    print("OPUI_LIFECYCLE_OK")


if __name__ == "__main__":
    main()
