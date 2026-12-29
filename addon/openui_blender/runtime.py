"""Stateful OpenUI runtime used by the Blender renderer.

The parser/evaluator is the vendored OpenUI Lang implementation. This module owns
host state, action execution, tool calls, and tree lookup — the parts a renderer
must provide natively on each platform.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import json
import queue
import threading
import time
import traceback
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .vendor.genui.lang import StreamParser, merge
from .vendor.genui.lang.ast import AST, Ref, RuntimeRef, StateRef, walk
from .vendor.genui.lang.errors import OpenUIError
from .vendor.genui.lang.evaluator import evaluate
from .vendor.genui.lang.rules import check_rules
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


def query_analysis(result) -> tuple[dict[str, set[str]], dict[str, set[str]], set[str], list[str], dict[str, set[str]], set[str]]:
    """Statically analyze query/state dependencies for one parsed program.

    Query args can reach another query or `$state` directly or through a value
    statement. The returned order is dependency-first, cycles plus their
    dependents are blocked, reverse maps a query to the queries reading it,
    and cyclic contains exactly the cycle members.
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
    return graph, state_graph, blocked, order, reverse, cyclic


class ToolNotFoundError(KeyError):
    def __init__(self, name: str, available: list[str]):
        self.tool_name = name
        self.available_tools = available
        hint = ", ".join(available) or "none"
        super().__init__(f"tool not found: {name} (available: {hint})")


def stable_call_key(tool_name: str, args: Any) -> str:
    """Stable-enough identity for one logical tool call, used to discard stale async results."""
    try:
        encoded = json.dumps(args, sort_keys=True, separators=(",", ":"), default=repr)
    except (TypeError, ValueError):
        encoded = repr(args)
    return f"{tool_name}::{encoded}"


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
    error_listeners: list[Callable[[list[dict[str, Any]]], None]] = field(default_factory=list)

    parser: StreamParser = field(init=False)
    result: Any = field(init=False, default=None)
    user_state: dict[str, Any] = field(default_factory=dict)
    query_results: dict[str, Any] = field(default_factory=dict)
    query_run_times: dict[str, float] = field(default_factory=dict)
    mutation_results: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    host_errors: list[str] = field(default_factory=list)
    form_fields: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    field_errors: dict[tuple[str, str], str] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    query_inflight: dict[str, dict[str, Any]] = field(default_factory=dict)
    mutation_inflight: dict[str, dict[str, Any]] = field(default_factory=dict)
    query_error_objects: dict[str, dict[str, Any]] = field(default_factory=dict)
    mutation_error_objects: dict[str, dict[str, Any]] = field(default_factory=dict)
    query_cycle_error_objects: dict[str, dict[str, Any]] = field(default_factory=dict)
    render_error_objects: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending_mutation_actions: dict[str, dict[str, Any]] = field(default_factory=dict)
    streaming: bool = False
    received_text: str = ""
    query_cycle_reported: bool = False
    epoch: int = 0
    _async_completions: queue.Queue = field(default_factory=queue.Queue)
    _last_error_emission: str | None = None

    def __post_init__(self) -> None:
        self.reset()
        self._last_error_emission = json.dumps([])

    def reset(self) -> None:
        self.epoch += 1
        self.parser = StreamParser(self.library, self.functions or {})
        self.result = self.parser.result()
        self.user_state = {}
        self.query_results = {}
        self.query_run_times = {}
        self.mutation_results = {}
        self.events = []
        self.host_errors = []
        self.form_fields = {}
        self.field_errors = {}
        self.tool_calls = []
        self.query_inflight = {}
        self.mutation_inflight = {}
        self.query_error_objects = {}
        self.mutation_error_objects = {}
        self.query_cycle_error_objects = {}
        self.render_error_objects = {}
        self.pending_mutation_actions = {}
        self._async_completions = queue.Queue()
        self.streaming = False
        self.received_text = ""
        self.query_cycle_reported = False

    def feed(self, chunk: str) -> Any:
        new_stream = not self.streaming and bool(self.received_text)
        if new_stream:
            self.epoch += 1
            self.user_state = {}
            self.query_results = {}
            self.query_run_times = {}
            self.mutation_results = {}
            self.query_inflight = {}
            self.mutation_inflight = {}
            self.query_error_objects = {}
            self.mutation_error_objects = {}
            self.query_cycle_error_objects = {}
            self.render_error_objects = {}
            self.pending_mutation_actions = {}
        self.streaming = True
        self.received_text += chunk
        self.result = self.parser.feed(chunk)
        if new_stream:
            self.emit_errors_if_changed()
        return self.result

    def end(self) -> Any:
        self.result = self.parser.end()
        self.streaming = False
        self.run_ready_queries()
        self.emit_errors_if_changed()
        return self.result

    def load_text(self, text: str, chunk_size: int = 0) -> Any:
        self.reset()
        if chunk_size <= 0:
            self.feed(text)
        else:
            for i in range(0, len(text), chunk_size):
                self.feed(text[i : i + chunk_size])
        return self.end()

    def load_merged_text(self, text: str) -> Any:
        """Replace the current program after an edit merge.

        User state and form fields intentionally survive: language.md requires parsing
        again never to erase user-entered state. Query and mutation caches are refreshed
        because their statements may have changed.
        """
        prior_state = {
            name: self.state_value(name)
            for name in set(self.result.state) | set(self.user_state)
        }
        self.epoch += 1
        self.parser = StreamParser(self.library, self.functions or {})
        self.received_text = text
        self.streaming = False
        self.result = self.parser.feed(text)
        self.result = self.parser.end()
        self.user_state = prior_state
        self.query_results = {}
        self.query_run_times = {}
        self.mutation_results = {}
        self.query_inflight = {}
        self.mutation_inflight = {}
        self.query_error_objects = {}
        self.mutation_error_objects = {}
        self.query_cycle_error_objects = {}
        self.render_error_objects = {}
        self.pending_mutation_actions = {}
        self.query_cycle_reported = False
        self.run_ready_queries()
        self.emit_errors_if_changed()
        return self.result

    def apply_patch(self, patch_text: str) -> Any:
        """Apply an edit-mode patch after the patch stream has finished."""
        if self.streaming:
            raise RuntimeError("apply_patch must wait until the patch stream ends")
        return self.load_merged_text(merge(self.received_text, patch_text))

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
        self.validate_input_element(element, scope, text)
        value_prop = element.props.get("value")
        if isinstance(value_prop, Binding):
            self.set_state(value_prop.target, text)
        return True

    def validate_input_element(self, element: Element, scope: str, value: Any) -> str | None:
        """Validate one Input and keep its first failing rule visible to the renderer."""
        rules = element.props.get("rules")
        error = check_rules(value, rules) if rules else None
        field_name = str(element.props.get("name") or element.statement_id or "")
        key = (scope, field_name)
        if error:
            self.field_errors[key] = error
        else:
            self.field_errors.pop(key, None)
        return error

    def input_elements_for_scope(self, scope: str) -> list[Element]:
        # Use one evaluation for the whole validation pass. As in element_lineage,
        # equal inputs belong to the first form in which they appear.
        inputs: list[Element] = []
        seen: dict[str | None, list[tuple[Element, str]]] = {}

        def visit(node: Any, current: str) -> None:
            if isinstance(node, Element):
                if node.type_name == "Form":
                    current = str(node.props.get("name") or "")
                elif node.type_name == "Input":
                    candidates = seen.setdefault(node.statement_id, [])
                    for previous, first_scope in candidates:
                        if previous is node or previous == node:
                            break
                    else:
                        first_scope = current
                        candidates.append((node, current))
                    if first_scope == scope:
                        inputs.append(node)
                node = node.props
            if isinstance(node, (list, dict)):
                for child in node.values() if isinstance(node, dict) else node:
                    visit(child, current)

        visit(self.evaluated_root(), "")
        return inputs

    def validate_form(self, scope: str) -> dict[str, str]:
        """Validate every Input in a form; return field errors by field name."""
        errors: dict[str, str] = {}
        for element in self.input_elements_for_scope(scope):
            field_name = str(element.props.get("name") or element.statement_id or "")
            value_prop = element.props.get("value")
            if isinstance(value_prop, Binding):
                value = self.state_value(value_prop.target)
            else:
                value = self.form_fields.get((scope, field_name), {}).get("value", element.props.get("value"))
            error = self.validate_input_element(element, scope, value)
            if error:
                errors[field_name] = error
        return errors

    def validation_block_event(self, element: Element | None, event_type: str, form_scope: str | None = None) -> dict[str, Any] | None:
        scope = self.form_scope_for(element) if form_scope is None else form_scope
        if not scope:
            return None
        errors = self.validate_form(scope)
        if not errors:
            return None
        return {
            "type": "validation-error",
            "blockedEventType": event_type,
            "formName": scope,
            "errors": errors,
        }

    def _fields_for_scope(self, scope: str) -> dict[str, dict[str, Any]]:
        return {
            field: dict(value)
            for (field_scope, field), value in self.form_fields.items()
            if field_scope == scope
        }

    def event_form_payload(self, element: Element | None = None, form_scope: str | None = None) -> dict[str, Any]:
        scope = self.form_scope_for(element) if form_scope is None else form_scope
        if scope:
            return {"formName": scope, "formState": {scope: self._fields_for_scope(scope)}}
        form_state: dict[str, Any] = {}
        for name in set(self.result.state) | set(self.user_state):
            form_state[name] = self.state_value(name)
        form_state.update(self._fields_for_scope(""))
        return {"formState": form_state}

    def refetch_queries_for(self, state_name: str) -> None:
        _graph, state_graph, blocked, order, _reverse, _cycle = query_analysis(self.result)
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
        return self._run_action_steps(list(plan.steps), element)

    def _run_action_steps(self, steps: list[dict[str, Any]], element: Element | None = None, form_scope: str | None = None) -> list[dict[str, Any]]:
        emitted: list[dict[str, Any]] = []
        internal_types = {
            "state", "state_reset", "query", "query-pending", "mutation", "mutation-pending",
            "tool-error", "runtime_error", "unknown_action_step", "validation-error",
        }
        for index, step in enumerate(steps):
            try:
                event = self.run_step(step, element, form_scope)
            except Exception as exc:  # a bad action must not crash Blender
                event = {"type": "runtime_error", "error": str(exc), "traceback": traceback.format_exc(limit=4)}
                self.host_errors.append(f"action {step.get('type')} failed: {exc}")
            if event is not None:
                emitted.append(event)
                if event.get("type") not in internal_types:
                    self.events.append(event)
            if event and event.get("type") == "mutation-pending":
                statement_id = event.get("statementId")
                self.pending_mutation_actions[statement_id] = {
                    "steps": steps[index + 1 :],
                    "element": element,
                    "form_scope": self.form_scope_for(element) if form_scope is None else form_scope,
                    "epoch": self.epoch,
                }
                break
            if step.get("type") == "run" and step.get("refType") == "mutation" and event and event.get("type") == "tool-error":
                break
        return emitted

    def run_step(self, step: dict[str, Any], element: Element | None = None, form_scope: str | None = None) -> dict[str, Any] | None:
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
            blocked = self.validation_block_event(element, "continue_conversation", form_scope)
            if blocked is not None:
                return blocked
            return {
                "type": "continue_conversation",
                "humanFriendlyMessage": step.get("message") or "",
                "params": {"context": step.get("context")},
                **self.event_form_payload(element, form_scope),
            }
        if kind == "open_url":
            blocked = self.validation_block_event(element, "open_url", form_scope)
            if blocked is not None:
                return blocked
            url = step.get("url") or ""
            if url:
                webbrowser.open(url)
            return {"type": "open_url", "params": {"url": url}, "humanFriendlyMessage": "", **self.event_form_payload(element, form_scope)}
        if kind == "custom_action":
            name = step.get("name") or ""
            blocked = self.validation_block_event(element, name, form_scope)
            if blocked is not None:
                return blocked
            params = dict(step.get("params") or {})
            event = {
                "type": name,
                "params": params,
                "humanFriendlyMessage": "",
                **self.event_form_payload(element, form_scope),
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
            raise ToolNotFoundError(name, sorted(self.tools))
        call_args = dict(args)
        self.tool_calls.append({"tool": name, "args": call_args})
        return tool(call_args)

    def _tool_error_object(self, source: str, statement_id: str, component: str, tool_name: str, exc: BaseException) -> dict[str, Any]:
        missing = isinstance(exc, ToolNotFoundError)
        hint = None
        if missing:
            available = getattr(exc, "available_tools", sorted(self.tools))
            hint = "Available tools: " + (", ".join(available) if available else "none")
        error = OpenUIError(
            source=source,
            code="tool-not-found" if missing else "tool-error",
            statement_id=statement_id,
            component=component,
            tool_name=tool_name,
            message=str(exc.args[0]) if missing and exc.args else str(exc),
            hint=hint,
        )
        return error.to_dict()

    def _is_async_result(self, value: Any) -> bool:
        return inspect.isawaitable(value) or isinstance(value, concurrent.futures.Future)

    def _start_async_tool(self, value: Any, meta: dict[str, Any]) -> None:
        """Resolve a coroutine/Future off Blender's main thread and queue its completion."""
        completions = self._async_completions
        epoch = self.epoch

        def runner() -> None:
            try:
                if isinstance(value, concurrent.futures.Future):
                    data = value.result()
                elif inspect.isawaitable(value):
                    async def resolve_awaitable():
                        return await value

                    data = asyncio.run(resolve_awaitable())
                else:
                    data = value
                completions.put({**meta, "epoch": epoch, "ok": True, "data": data})
            except BaseException as exc:  # async tool failures are host errors, never crashes
                completions.put({**meta, "epoch": epoch, "ok": False, "error": exc})

        threading.Thread(target=runner, name=f"openui-{meta.get('kind', 'tool')}-{meta.get('statementId', '')}", daemon=True).start()

    def poll_async_tools(self) -> list[dict[str, Any]]:
        """Apply queued async tool completions on the host thread.

        Blender calls this from its UI timer; tests and other hosts can call it after
        interaction. Stale generations and stale argument keys are discarded.
        """
        events: list[dict[str, Any]] = []
        while True:
            try:
                item = self._async_completions.get_nowait()
            except queue.Empty:
                break
            if item.get("epoch") != self.epoch:
                continue
            if item.get("kind") == "query":
                event = self._complete_async_query(item)
            elif item.get("kind") == "mutation":
                event = self._complete_async_mutation(item)
            else:
                continue
            if event is not None:
                events.append(event)
        return events

    def wait_for_async_tools(self, timeout: float = 2.0) -> list[dict[str, Any]]:
        """Test/helper hook: poll until no async tool remains or timeout expires."""
        deadline = time.monotonic() + timeout
        events: list[dict[str, Any]] = []
        while (self.query_inflight or self.mutation_inflight) and time.monotonic() < deadline:
            events.extend(self.poll_async_tools())
            if self.query_inflight or self.mutation_inflight:
                time.sleep(0.005)
        events.extend(self.poll_async_tools())
        return events

    def run_ready_queries(self) -> None:
        """Run ready queries in dependency order.

        Synchronous tools finish in this pass; coroutine/Future tools finish
        through poll_async_tools and then cascade to dependents. Cyclic queries
        and their dependents remain at their defaults and are reported once.
        """
        graph, _state_graph, blocked, order, _reverse, cycle = query_analysis(self.result)
        if blocked and not self.query_cycle_reported:
            self.host_errors.append("query-cycle: " + ", ".join(sorted(blocked)))
            for statement_id in sorted(cycle):
                self.query_cycle_error_objects[statement_id] = OpenUIError(
                    source="parser",
                    code="query-cycle",
                    statement_id=statement_id,
                    component="Query",
                    message="Queries read each other's results: " + ", ".join(sorted(cycle)),
                    hint="Break the result reference cycle; dependent queries wait until the cycle is removed",
                ).to_dict()
            self.query_cycle_reported = True
        for statement_id in order:
            if statement_id in blocked or statement_id in self.query_results:
                continue
            if all(dep in self.query_results for dep in graph.get(statement_id, ())):
                self.run_query_and_dependents(statement_id)

    def _cascade_query_dependents(self, statement_id: str, before: Any, after: Any, missing: Any, seen: set[str]) -> None:
        if before is not missing and before == after:
            return
        graph, _state_graph, blocked, order, reverse, _cycle = query_analysis(self.result)
        position = {query_id: index for index, query_id in enumerate(order)}
        dependents = sorted(reverse.get(statement_id, ()), key=lambda query_id: position.get(query_id, 0))
        for dependent in dependents:
            if dependent in blocked or dependent in seen:
                continue
            if all(dep in self.query_results for dep in graph.get(dependent, ())):
                self.run_query_and_dependents(dependent, force=True, seen=seen)

    def run_query_and_dependents(self, statement_id: str, force: bool = False, seen: set[str] | None = None) -> dict[str, Any]:
        """Run one query, then refresh dependents when its result changed."""
        graph, _state_graph, blocked, _order, _reverse, _cycle = query_analysis(self.result)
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
        self._cascade_query_dependents(statement_id, before, after, missing, seen)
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
        graph, _state_graph, blocked, order, _reverse, _cycle = query_analysis(self.result)
        due: list[str] = []
        for statement_id in order:
            if statement_id in blocked or statement_id not in self.query_results or statement_id in self.query_inflight:
                continue
            interval = self.refresh_interval(statement_id)
            if interval is None:
                continue
            if now - self.query_run_times.get(statement_id, 0.0) >= interval:
                due.append(statement_id)
        return due

    def run_due_refreshes(self, now: float | None = None) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = self.poll_async_tools()
        for statement_id in self.due_query_refreshes(now):
            event = self.run_query_and_dependents(statement_id, force=True)
            if event.get("type") == "query":
                events.append(event)
        return events

    def run_query(self, statement_id: str, force: bool = False) -> dict[str, Any]:
        query = self._query_statements().get(statement_id)
        if query is None:
            return {"type": "tool-error", "statementId": statement_id, "error": "query not found"}
        tool_name = ""
        try:
            tool_name = str(self.evaluate_ast(query.tool))
            args = self.evaluate_ast(query.args) or {}
            if not isinstance(args, dict):
                args = {}
            key = stable_call_key(tool_name, args)
            inflight = self.query_inflight.get(statement_id)
            if inflight is not None and inflight.get("key") == key:
                if force:
                    inflight["needs_refetch"] = True
                return {"type": "query-pending", "statementId": statement_id, "tool": tool_name, "deduplicated": True}

            data = self._call_tool(tool_name, args)
            if self._is_async_result(data):
                missing = object()
                meta = {
                    "kind": "query",
                    "statementId": statement_id,
                    "tool": tool_name,
                    "args": dict(args),
                    "key": key,
                    "previous": self.query_results.get(statement_id, missing),
                    "had_previous": statement_id in self.query_results,
                }
                self.query_inflight[statement_id] = meta
                self._start_async_tool(data, meta)
                return {"type": "query-pending", "statementId": statement_id, "tool": tool_name}

            self.query_results[statement_id] = data
            self.query_run_times[statement_id] = time.monotonic()
            self.query_error_objects.pop(statement_id, None)
            self.emit_errors_if_changed()
            return {"type": "query", "statementId": statement_id, "tool": tool_name, "data": data}
        except Exception as exc:
            code = "tool-not-found" if isinstance(exc, ToolNotFoundError) else "tool-error"
            self.query_error_objects[statement_id] = self._tool_error_object("query", statement_id, "Query", tool_name, exc)
            self.host_errors.append(f"query {statement_id} failed: {exc}")
            self.emit_errors_if_changed()
            return {"type": "tool-error", "statementId": statement_id, "error": str(exc), "code": code}

    def _complete_async_query(self, item: dict[str, Any]) -> dict[str, Any] | None:
        statement_id = item.get("statementId")
        inflight = self.query_inflight.get(statement_id)
        if inflight is None or inflight.get("key") != item.get("key"):
            return None  # stale arguments or a newer call superseded this one
        del self.query_inflight[statement_id]

        event: dict[str, Any]
        if item.get("ok"):
            data = item.get("data")
            missing = object()
            before = inflight.get("previous", missing) if inflight.get("had_previous") else missing
            self.query_results[statement_id] = data
            self.query_run_times[statement_id] = time.monotonic()
            self.query_error_objects.pop(statement_id, None)
            self.emit_errors_if_changed()
            self._cascade_query_dependents(statement_id, before, data, missing, set())
            event = {"type": "query", "statementId": statement_id, "tool": item.get("tool"), "data": data}
        else:
            exc = item.get("error")
            message = str(exc)
            self.query_error_objects[statement_id] = self._tool_error_object(
                "query", statement_id, "Query", str(item.get("tool") or ""), exc if isinstance(exc, BaseException) else Exception(message)
            )
            self.host_errors.append(f"query {statement_id} failed: {message}")
            self.emit_errors_if_changed()
            event = {"type": "tool-error", "statementId": statement_id, "error": message, "code": self.query_error_objects[statement_id]["code"]}

        if inflight.get("needs_refetch"):
            self.run_query_and_dependents(statement_id, force=True)
        return event

    def query_loading_ids(self) -> list[str]:
        return sorted(self.query_inflight)

    def query_refetching_ids(self) -> list[str]:
        return sorted(statement_id for statement_id in self.query_inflight if statement_id in self.query_results)

    def query_snapshot(self) -> dict[str, Any]:
        """Host-facing query snapshot, including the reserved loading/error keys."""
        snapshot = dict(self.query_results)
        snapshot["__openui_loading"] = self.query_loading_ids()
        snapshot["__openui_refetching"] = self.query_refetching_ids()
        snapshot["__openui_errors"] = [
            *self.query_error_objects.values(),
            *self.mutation_error_objects.values(),
        ]
        return snapshot

    def error_objects(self) -> list[dict[str, Any]]:
        """Structured parser/runtime/tool errors in the OpenUI wire shape."""
        parser_errors = []
        for error in getattr(self.result, "errors", []) or []:
            parser_errors.append(error.to_dict() if hasattr(error, "to_dict") else {"source": "parser", "code": "parse-failed", "message": str(error)})
        return [
            *parser_errors,
            *self.query_cycle_error_objects.values(),
            *self.render_error_objects.values(),
            *self.query_error_objects.values(),
            *self.mutation_error_objects.values(),
        ]

    def register_error_listener(self, listener: Callable[[list[dict[str, Any]]], None]) -> None:
        self.error_listeners.append(listener)

    def emit_errors_if_changed(self) -> bool:
        """Emit the structured error list only when it changed, including recovery to []."""
        errors = self.error_objects()
        try:
            signature = json.dumps(errors, sort_keys=True, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            signature = repr(errors)
        if signature == self._last_error_emission:
            return False
        self._last_error_emission = signature
        for listener in list(self.error_listeners):
            try:
                listener(errors)
            except Exception as exc:  # error observers must not crash the renderer
                message = f"error listener failed: {exc}"
                if message not in self.host_errors:
                    self.host_errors.append(message)
        return True

    def run_mutation(self, statement_id: str) -> dict[str, Any]:
        mutation = self._mutation_statements().get(statement_id)
        if mutation is None:
            return {"type": "tool-error", "statementId": statement_id, "error": "mutation not found"}
        current = self.mutation_results.get(statement_id, {})
        if current.get("status") == "loading":
            return {"type": "tool-error", "statementId": statement_id, "error": "mutation already running"}
        self.mutation_results[statement_id] = {"status": "loading", "data": None, "error": None}
        tool_name = ""
        try:
            tool_name = str(self.evaluate_ast(mutation.tool))
            args = self.evaluate_ast(mutation.args) or {}
            if not isinstance(args, dict):
                args = {}
            data = self._call_tool(tool_name, args)
            if self._is_async_result(data):
                meta = {
                    "kind": "mutation",
                    "statementId": statement_id,
                    "tool": tool_name,
                    "args": dict(args),
                    "key": stable_call_key(tool_name, args),
                }
                self.mutation_inflight[statement_id] = meta
                self._start_async_tool(data, meta)
                return {"type": "mutation-pending", "statementId": statement_id, "tool": tool_name}

            result = {"status": "success", "data": data, "error": None}
            self.mutation_results[statement_id] = result
            self.mutation_error_objects.pop(statement_id, None)
            self.emit_errors_if_changed()
            return {"type": "mutation", "statementId": statement_id, "tool": tool_name, "result": result}
        except Exception as exc:
            code = "tool-not-found" if isinstance(exc, ToolNotFoundError) else "tool-error"
            result = {"status": "error", "data": None, "error": str(exc), "code": code}
            self.mutation_results[statement_id] = result
            self.mutation_error_objects[statement_id] = self._tool_error_object("mutation", statement_id, "Mutation", tool_name, exc)
            self.host_errors.append(f"mutation {statement_id} failed: {exc}")
            self.emit_errors_if_changed()
            return {"type": "tool-error", "statementId": statement_id, "error": str(exc), "code": code}

    def _complete_async_mutation(self, item: dict[str, Any]) -> dict[str, Any] | None:
        statement_id = item.get("statementId")
        inflight = self.mutation_inflight.get(statement_id)
        if inflight is None or inflight.get("key") != item.get("key"):
            return None
        del self.mutation_inflight[statement_id]

        if item.get("ok"):
            result = {"status": "success", "data": item.get("data"), "error": None}
            self.mutation_results[statement_id] = result
            self.mutation_error_objects.pop(statement_id, None)
            self.emit_errors_if_changed()
            event = {"type": "mutation", "statementId": statement_id, "tool": item.get("tool"), "result": result}
        else:
            exc = item.get("error")
            message = str(exc)
            error_object = self._tool_error_object(
                "mutation", statement_id, "Mutation", str(item.get("tool") or ""), exc if isinstance(exc, BaseException) else Exception(message)
            )
            result = {"status": "error", "data": None, "error": message, "code": error_object["code"]}
            self.mutation_results[statement_id] = result
            self.mutation_error_objects[statement_id] = error_object
            self.host_errors.append(f"mutation {statement_id} failed: {message}")
            self.emit_errors_if_changed()
            event = {"type": "tool-error", "statementId": statement_id, "error": message, "code": error_object["code"]}

        pending = self.pending_mutation_actions.pop(statement_id, None)
        if pending is not None and pending.get("epoch") == self.epoch and result["status"] == "success":
            self._run_action_steps(list(pending.get("steps") or []), pending.get("element"), pending.get("form_scope"))
        return event


def make_runtime() -> OpenUIRuntime:
    functions = {"Upper": lambda args: str(args.get("text") or "").upper()}
    return OpenUIRuntime(load_library(), functions=functions)
