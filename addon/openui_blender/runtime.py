"""Stateful OpenUI runtime used by the Blender renderer.

The parser/evaluator is the vendored OpenUI Lang implementation. This module owns
host state, action execution, tool calls, and tree lookup — the parts a renderer
must provide natively on each platform.
"""

from __future__ import annotations

import json
import time
import traceback
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .vendor.genui.lang import StreamParser
from .vendor.genui.lang.ast import AST, Ref, RuntimeRef, StateRef, walk
from .vendor.genui.lang.evaluator import evaluate
from .vendor.genui.lang.values import ActionPlan, Binding, Element

Tool = Callable[[dict[str, Any]], Any]
ActionHandler = Callable[[dict[str, Any]], str | None]


def load_library() -> dict[str, Any]:
    path = Path(__file__).with_name("blender_library.json")
    return json.loads(path.read_text(encoding="utf-8"))


def walk_elements(node: Any):
    if isinstance(node, Element):
        yield node
        for value in node.props.values():
            yield from walk_elements(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk_elements(value)
    elif isinstance(node, dict):
        for value in node.values():
            yield from walk_elements(value)


def element_at_path(root: Element | None, path: str) -> Element | None:
    """Find an element using the renderer path assigned while drawing.

    Paths look like ``root/children/1``. They are stable for one rendered frame and
    avoid serializing action ASTs into Blender operator properties.
    """
    if root is None:
        return None
    if path in ("", "root"):
        return root
    parts = path.split("/")[1:] if path.startswith("root/") else path.split("/")
    current: Any = root
    try:
        for part in parts:
            if isinstance(current, Element):
                current = current.props[part]
            elif isinstance(current, list):
                current = current[int(part)]
            else:
                return None
        return current if isinstance(current, Element) else None
    except (KeyError, IndexError, ValueError, TypeError):
        return None


def find_by_statement_id(root: Element | None, statement_id: str) -> Element | None:
    for element in walk_elements(root):
        if element.statement_id == statement_id:
            return element
    return None


def element_lineage(root: Element | None, target: Element) -> list[Element]:
    """Ancestor chain for ``target``, outermost first, including ``target``."""
    found: list[Element] = []

    def visit(node: Any, trail: list[Element]) -> bool:
        if isinstance(node, Element):
            current = [*trail, node]
            if node is target or node == target:
                found.extend(current)
                return True
            for value in node.props.values():
                if visit(value, current):
                    return True
        elif isinstance(node, list):
            for value in node:
                if visit(value, trail):
                    return True
        elif isinstance(node, dict):
            for value in node.values():
                if visit(value, trail):
                    return True
        return False

    visit(root, [])
    return found


def refs_in_ast(node: AST | None) -> tuple[list[str], list[str]]:
    """Return statement references and `$state` references in first-seen order."""
    if node is None:
        return [], []
    refs: dict[str, None] = {}
    states: dict[str, None] = {}

    def visit(n) -> None:
        if isinstance(n, (Ref, RuntimeRef)):
            refs.setdefault(n.n, None)
        elif isinstance(n, StateRef):
            states.setdefault(n.n, None)

    walk(node, visit)
    return list(refs), list(states)


def query_analysis(result) -> tuple[dict[str, set[str]], dict[str, set[str]], set[str], list[str], dict[str, set[str]]]:
    """Statically analyze query/state dependencies for one parsed program.

    Query args can reach another query or `$state` directly or through a value
    statement. The returned order is dependency-first, cycles plus their
    dependents are blocked, and reverse maps a query to the queries reading it.
    """
    query_ids = {q.statement_id for q in getattr(result, "queries", []) or []}
    statements = getattr(result, "statement_map", {}) or {}
    query_by_id = {q.statement_id: q for q in getattr(result, "queries", []) or []}
    memo: dict[str, tuple[set[str], set[str]]] = {}

    def expand(statement_id: str, visiting: set[str]) -> tuple[set[str], set[str]]:
        if statement_id in memo:
            cached = memo[statement_id]
            return set(cached[0]), set(cached[1])
        if statement_id in visiting:
            return set(), set()

        query = query_by_id.get(statement_id)
        statement = statements.get(statement_id)
        nodes = []
        if query is not None:
            nodes.extend([query.tool, query.args])
        elif statement is not None:
            nodes.append(statement.expr)

        refs: list[str] = []
        state_refs: list[str] = []
        for node in nodes:
            node_refs, node_states = refs_in_ast(node)
            refs.extend(x for x in node_refs if x not in refs)
            state_refs.extend(x for x in node_states if x not in state_refs)

        query_deps = {ref for ref in refs if ref in query_ids}
        state_deps = set(state_refs)
        next_visiting = {*visiting, statement_id}
        for ref in refs:
            if ref in query_ids or ref not in statements:
                continue
            child_queries, child_states = expand(ref, next_visiting)
            query_deps.update(child_queries)
            state_deps.update(child_states)

        memo[statement_id] = (set(query_deps), set(state_deps))
        return query_deps, state_deps

    graph: dict[str, set[str]] = {}
    state_graph: dict[str, set[str]] = {}
    for query_id in query_ids:
        graph[query_id], state_graph[query_id] = expand(query_id, set())

    def closure(query_id: str) -> set[str]:
        seen: set[str] = set()
        stack = list(graph.get(query_id, ()))
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(graph.get(current, ()) - seen)
        return seen

    cyclic = {query_id for query_id in query_ids if query_id in closure(query_id)}
    reverse: dict[str, set[str]] = {query_id: set() for query_id in query_ids}
    for query_id, deps in graph.items():
        for dep in deps:
            reverse.setdefault(dep, set()).add(query_id)

    blocked = set(cyclic)
    stack = list(cyclic)
    while stack:
        current = stack.pop()
        for dependent in reverse.get(current, ()):
            if dependent not in blocked:
                blocked.add(dependent)
                stack.append(dependent)

    order: list[str] = []
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(query_id: str) -> None:
        if query_id in visited or query_id in visiting:
            return
        visiting.add(query_id)
        for dep in graph.get(query_id, ()):
            if dep in query_ids:
                visit(dep)
        visiting.discard(query_id)
        visited.add(query_id)
        order.append(query_id)

    for query_id in sorted(query_ids):
        visit(query_id)
    return graph, state_graph, blocked, order, reverse


@dataclass
class OpenUIRuntime:
    """One rendered OpenUI program.

    The runtime deliberately keeps user-written state outside the parser. Reparsing
    a stream therefore never erases state produced by interaction, matching the
    OpenUI state rules.
    """

    library: Mapping[str, Any]
    functions: Mapping[str, Callable[[dict[str, Any]], Any]] | None = None
    tools: dict[str, Tool] = field(default_factory=dict)
    action_handlers: dict[str, ActionHandler] = field(default_factory=dict)
    state_listeners: dict[str, list[Callable[[Any], None]]] = field(default_factory=dict)

    parser: StreamParser = field(init=False)
    result: Any = field(init=False, default=None)
    user_state: dict[str, Any] = field(default_factory=dict)
    query_results: dict[str, Any] = field(default_factory=dict)
    query_run_times: dict[str, float] = field(default_factory=dict)
    mutation_results: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    host_errors: list[str] = field(default_factory=list)
    form_fields: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    streaming: bool = False
    received_text: str = ""
    query_cycle_reported: bool = False

    def __post_init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.parser = StreamParser(self.library, self.functions or {})
        self.result = self.parser.result()
        self.user_state = {}
        self.query_results = {}
        self.query_run_times = {}
        self.mutation_results = {}
        self.events = []
        self.host_errors = []
        self.form_fields = {}
        self.tool_calls = []
        self.streaming = False
        self.received_text = ""
        self.query_cycle_reported = False

    def feed(self, chunk: str) -> Any:
        if not self.streaming and self.received_text:
            self.user_state = {}
            self.query_results = {}
            self.query_run_times = {}
            self.mutation_results = {}
        self.streaming = True
        self.received_text += chunk
        self.result = self.parser.feed(chunk)
        return self.result

    def end(self) -> Any:
        self.result = self.parser.end()
        self.streaming = False
        self.run_ready_queries()
        return self.result

    def load_text(self, text: str, chunk_size: int = 0) -> Any:
        self.reset()
        if chunk_size <= 0:
            self.feed(text)
        else:
            for i in range(0, len(text), chunk_size):
                self.feed(text[i : i + chunk_size])
        return self.end()

    def evaluation(self) -> Any:
        return self.result.evaluate(
            state=self.user_state,
            queries=self.query_results,
            mutations=self.mutation_results,
        )

    def evaluated_root(self) -> Element | None:
        try:
            return self.evaluation().root
        except Exception as exc:  # renderers must contain model/runtime mistakes
            self.host_errors.append(f"evaluation failed: {exc}")
            return None

    def eval_context(self) -> Any:
        return self.result.eval_context(
            state=self.user_state,
            queries=self.query_results,
            mutations=self.mutation_results,
        )

    def state_value(self, name: str) -> Any:
        if name in self.user_state:
            return self.user_state[name]
        return self.result.state.get(name)

    def set_state(self, name: str, value: Any) -> None:
        self.user_state[name] = value
        self.notify_state_listeners(name)
        if not self.streaming:
            self.refetch_queries_for(name)

    def reset_state(self, names: list[str]) -> None:
        for name in names:
            self.user_state[name] = self.result.state.get(name)
            self.notify_state_listeners(name)
            if not self.streaming:
                self.refetch_queries_for(name)

    def form_scope_for(self, element: Element | None) -> str:
        if element is None:
            return ""
        lineage = element_lineage(self.evaluated_root(), element)
        for ancestor in reversed(lineage[:-1]):
            if ancestor.type_name == "Form":
                return str(ancestor.props.get("name") or "")
        return ""

    def type_input(self, statement_id: str, text: str) -> bool:
        """Simulate typing in an Input identified by its statement name."""
        element = find_by_statement_id(self.evaluated_root(), statement_id)
        if element is None or element.type_name != "Input":
            return False
        field_name = str(element.props.get("name") or statement_id)
        scope = self.form_scope_for(element)
        self.form_fields[(scope, field_name)] = {"value": text, "componentType": "input"}
        value_prop = element.props.get("value")
        if isinstance(value_prop, Binding):
            self.set_state(value_prop.target, text)
        return True

    def _fields_for_scope(self, scope: str) -> dict[str, dict[str, Any]]:
        return {
            field: dict(value)
            for (field_scope, field), value in self.form_fields.items()
            if field_scope == scope
        }

    def event_form_payload(self, element: Element | None = None) -> dict[str, Any]:
        scope = self.form_scope_for(element)
        if scope:
            return {"formName": scope, "formState": {scope: self._fields_for_scope(scope)}}
        form_state: dict[str, Any] = {}
        for name in set(self.result.state) | set(self.user_state):
            form_state[name] = self.state_value(name)
        form_state.update(self._fields_for_scope(""))
        return {"formState": form_state}

    def refetch_queries_for(self, state_name: str) -> None:
        _graph, state_graph, blocked, order, _reverse = query_analysis(self.result)
        seen: set[str] = set()
        for statement_id in order:
            if statement_id in blocked or statement_id in seen:
                continue
            if state_name in state_graph.get(statement_id, ()):
                self.run_query_and_dependents(statement_id, force=True, seen=seen)

    def evaluate_ast(self, expr: AST | None) -> Any:
        if expr is None:
            return None
        return evaluate(expr, self.eval_context())

    def register_tool(self, name: str, tool: Tool) -> None:
        self.tools[name] = tool

    def register_action(self, name: str, handler: ActionHandler) -> None:
        self.action_handlers[name] = handler

    def register_state_listener(self, name: str, listener: Callable[[Any], None]) -> None:
        self.state_listeners.setdefault(name, []).append(listener)

    def notify_state_listeners(self, name: str) -> None:
        for listener in self.state_listeners.get(name, []):
            try:
                listener(self.state_value(name))
            except Exception as exc:  # host listeners must not crash interaction
                self.host_errors.append(f"state listener {name} failed: {exc}")

    def trigger_element_action(self, path: str, prop: str = "action") -> list[dict[str, Any]]:
        root = self.evaluated_root()
        element = element_at_path(root, path)
        if element is None:
            self.host_errors.append(f"action target disappeared: {path}")
            return []
        plan = element.props.get(prop)
        if plan is None and prop == "action":
            label = element.props.get("label") or element.type_name
            plan = ActionPlan([{"type": "continue_conversation", "message": str(label)}])
        if not isinstance(plan, ActionPlan):
            self.host_errors.append(f"{element.type_name}.{prop} is not an action")
            return []
        return self.run_action_plan(plan, element)

    def run_action_plan(self, plan: ActionPlan, element: Element | None = None) -> list[dict[str, Any]]:
        emitted: list[dict[str, Any]] = []
        internal_types = {"state", "state_reset", "query", "mutation", "tool-error", "runtime_error", "unknown_action_step"}
        for step in plan.steps:
            try:
                event = self.run_step(step, element)
            except Exception as exc:  # a bad action must not crash Blender
                event = {"type": "runtime_error", "error": str(exc), "traceback": traceback.format_exc(limit=4)}
                self.host_errors.append(f"action {step.get('type')} failed: {exc}")
            if event is not None:
                emitted.append(event)
                if event.get("type") not in internal_types:
                    self.events.append(event)
            if step.get("type") == "run" and step.get("refType") == "mutation" and event and event.get("type") == "tool-error":
                break
        return emitted

    def run_step(self, step: dict[str, Any], element: Element | None = None) -> dict[str, Any] | None:
        kind = step.get("type")
        if kind == "set":
            value = self.evaluate_ast(step.get("valueAST"))
            self.set_state(step["target"], value)
            return {"type": "state", "target": step["target"], "value": value}
        if kind == "reset":
            self.reset_state(list(step.get("targets") or []))
            return {"type": "state_reset", "targets": list(step.get("targets") or [])}
        if kind == "run":
            statement_id = step.get("statementId")
            ref_type = step.get("refType")
            if ref_type == "mutation":
                return self.run_mutation(statement_id)
            return self.run_query_and_dependents(statement_id, force=True)
        if kind == "continue_conversation":
            return {
                "type": "continue_conversation",
                "humanFriendlyMessage": step.get("message") or "",
                "params": {"context": step.get("context")},
                **self.event_form_payload(element),
            }
        if kind == "open_url":
            url = step.get("url") or ""
            if url:
                webbrowser.open(url)
            return {"type": "open_url", "params": {"url": url}, "humanFriendlyMessage": "", **self.event_form_payload(element)}
        if kind == "custom_action":
            name = step.get("name") or ""
            params = dict(step.get("params") or {})
            event = {
                "type": name,
                "params": params,
                "humanFriendlyMessage": "",
                **self.event_form_payload(element),
            }
            handler = self.action_handlers.get(name)
            if handler is not None:
                message = handler(params)
                if message:
                    event["humanFriendlyMessage"] = message
            else:
                event["unhandled"] = True
            return event
        return {"type": "unknown_action_step", "step": dict(step)}

    def _query_statements(self) -> dict[str, Any]:
        return {q.statement_id: q for q in getattr(self.result, "queries", [])}

    def _mutation_statements(self) -> dict[str, Any]:
        return {m.statement_id: m for m in getattr(self.result, "mutations", [])}

    def _call_tool(self, name: str, args: dict[str, Any]) -> Any:
        tool = self.tools.get(name)
        if tool is None:
            available = ", ".join(sorted(self.tools)) or "none"
            raise KeyError(f"tool not found: {name} (available: {available})")
        call_args = dict(args)
        self.tool_calls.append({"tool": name, "args": call_args})
        return tool(call_args)

    def run_ready_queries(self) -> None:
        """Run ready queries in dependency order.

        Local Blender tools are synchronous, so once a dependency succeeds its
        dependents can become ready in the same scheduling pass. Cyclic queries
        and their dependents remain at their defaults and are reported once.
        """
        graph, _state_graph, blocked, order, _reverse = query_analysis(self.result)
        if blocked and not self.query_cycle_reported:
            self.host_errors.append("query-cycle: " + ", ".join(sorted(blocked)))
            self.query_cycle_reported = True
        for statement_id in order:
            if statement_id in blocked or statement_id in self.query_results:
                continue
            if all(dep in self.query_results for dep in graph.get(statement_id, ())):
                self.run_query_and_dependents(statement_id)

    def run_query_and_dependents(self, statement_id: str, force: bool = False, seen: set[str] | None = None) -> dict[str, Any]:
        """Run one query, then refresh dependents when its result changed."""
        graph, _state_graph, blocked, order, reverse = query_analysis(self.result)
        if statement_id in blocked:
            return {"type": "tool-error", "statementId": statement_id, "error": "query-cycle"}
        seen = seen if seen is not None else set()
        if statement_id in seen:
            return {"type": "query", "statementId": statement_id, "skipped": "already-running"}
        seen.add(statement_id)

        missing = object()
        before = self.query_results.get(statement_id, missing)
        event = self.run_query(statement_id, force=force)
        if event.get("type") != "query":
            return event
        after = self.query_results.get(statement_id, missing)
        if before is not missing and before == after:
            return event

        position = {query_id: index for index, query_id in enumerate(order)}
        dependents = sorted(reverse.get(statement_id, ()), key=lambda query_id: position.get(query_id, 0))
        for dependent in dependents:
            if dependent in blocked or dependent in seen:
                continue
            if all(dep in self.query_results for dep in graph.get(dependent, ())):
                self.run_query_and_dependents(dependent, force=True, seen=seen)
        return event

    def refresh_interval(self, statement_id: str) -> float | None:
        query = self._query_statements().get(statement_id)
        if query is None or query.refresh is None:
            return None
        try:
            value = self.evaluate_ast(query.refresh)
            seconds = float(value)
        except (TypeError, ValueError):
            return None
        return seconds if seconds > 0 else None

    def due_query_refreshes(self, now: float | None = None) -> list[str]:
        now = time.monotonic() if now is None else now
        graph, _state_graph, blocked, order, _reverse = query_analysis(self.result)
        due: list[str] = []
        for statement_id in order:
            if statement_id in blocked or statement_id not in self.query_results:
                continue
            interval = self.refresh_interval(statement_id)
            if interval is None:
                continue
            if now - self.query_run_times.get(statement_id, 0.0) >= interval:
                due.append(statement_id)
        return due

    def run_due_refreshes(self, now: float | None = None) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for statement_id in self.due_query_refreshes(now):
            event = self.run_query_and_dependents(statement_id, force=True)
            if event.get("type") == "query":
                events.append(event)
        return events

    def run_query(self, statement_id: str, force: bool = False) -> dict[str, Any]:
        query = self._query_statements().get(statement_id)
        if query is None:
            return {"type": "tool-error", "statementId": statement_id, "error": "query not found"}
        try:
            tool_name = self.evaluate_ast(query.tool)
            args = self.evaluate_ast(query.args) or {}
            if not isinstance(args, dict):
                args = {}
            data = self._call_tool(str(tool_name), args)
            self.query_results[statement_id] = data
            self.query_run_times[statement_id] = time.monotonic()
            return {"type": "query", "statementId": statement_id, "tool": tool_name, "data": data}
        except Exception as exc:
            code = "tool-not-found" if isinstance(exc, KeyError) else "tool-error"
            self.host_errors.append(f"query {statement_id} failed: {exc}")
            return {"type": "tool-error", "statementId": statement_id, "error": str(exc), "code": code}

    def run_mutation(self, statement_id: str) -> dict[str, Any]:
        mutation = self._mutation_statements().get(statement_id)
        if mutation is None:
            return {"type": "tool-error", "statementId": statement_id, "error": "mutation not found"}
        current = self.mutation_results.get(statement_id, {})
        if current.get("status") == "loading":
            return {"type": "tool-error", "statementId": statement_id, "error": "mutation already running"}
        self.mutation_results[statement_id] = {"status": "loading", "data": None, "error": None}
        try:
            tool_name = self.evaluate_ast(mutation.tool)
            args = self.evaluate_ast(mutation.args) or {}
            if not isinstance(args, dict):
                args = {}
            data = self._call_tool(str(tool_name), args)
            result = {"status": "success", "data": data, "error": None}
            self.mutation_results[statement_id] = result
            return {"type": "mutation", "statementId": statement_id, "tool": tool_name, "result": result}
        except Exception as exc:
            code = "tool-not-found" if isinstance(exc, KeyError) else "tool-error"
            result = {"status": "error", "data": None, "error": str(exc), "code": code}
            self.mutation_results[statement_id] = result
            self.host_errors.append(f"mutation {statement_id} failed: {exc}")
            return {"type": "tool-error", "statementId": statement_id, "error": str(exc), "code": code}


def make_runtime() -> OpenUIRuntime:
    functions = {"Upper": lambda args: str(args.get("text") or "").upper()}
    return OpenUIRuntime(load_library(), functions=functions)
