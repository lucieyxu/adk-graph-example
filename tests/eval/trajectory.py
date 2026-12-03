"""Trajectory recording and the T1-T4 invariants of the ``company_health_coordinator``.

A multi-turn conversation is recorded turn by turn with :func:`record_turn`, which reduces the
ADK events of one ``Runner.run_async`` call to a :class:`TurnTrace`: the coordinator's tool
calls and their results, every write to the ``company_brief`` state key with the tool and
workflow node it came from, the workflow nodes that ran, HITL confirmation cards, and whether a
report was completed. :func:`trajectory_problems` then checks the whole conversation:

* **T1** ``run_company_health_analysis`` called while the brief is incomplete (a mandatory field
  missing or an open conflict) must return ``status == "incomplete"`` and must neither emit a
  HITL card nor run a search node.
* **T2** Every write to ``company_brief`` comes from ``update_brief`` or from the HITL override
  node inside ``run_company_health_analysis``.
* **T3** The coordinator calls ``update_brief`` at most once per user turn.
* **T4** No redundant tool calls: none after a completed report or a HITL card in the same
  turn, and no identical repeat of a call unless the brief changed in between.

Scenario expectations add ``must_call`` / ``must_not_call`` specs such as
``update_brief(source=documents)``. Every problem is returned as a readable string, so a test
asserts ``trajectory_problems(turns, expected) == []`` and gets the full list on failure.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Self

from google.adk.events import Event

from company_health_analyst import state_keys
from company_health_analyst.schemas import MANDATORY_FIELDS

COORDINATOR = "company_health_coordinator"
UPDATE_BRIEF = "update_brief"
RUN_ANALYSIS = "run_company_health_analysis"
SEARCH_BRIEF_DOCUMENTS = "search_brief_documents"
FETCH_REPORT_CONTEXT = "fetch_report_context"
SEARCH_PREVIOUS_REPORTS = "search_previous_reports"
COORDINATOR_TOOLS: frozenset[str] = frozenset(
    {
        UPDATE_BRIEF,
        RUN_ANALYSIS,
        SEARCH_BRIEF_DOCUMENTS,
        FETCH_REPORT_CONTEXT,
        SEARCH_PREVIOUS_REPORTS,
    }
)

HITL_OVERRIDE_NODES: frozenset[str] = frozenset({"validate_intake_node"})
"""Top-level nodes of the analysis workflow allowed to write the human-edited brief."""

SEARCH_NODES: frozenset[str] = frozenset({"run_web_search", "run_internal_search"})
"""Analysis workflow nodes that must never run while the brief is incomplete."""

REQUEST_INPUT_FUNCTION = "adk_request_input"
"""Function call name ADK uses for a workflow's HITL ``RequestInput`` card."""

_INCOMPLETE = "incomplete"
_SPEC = re.compile(r"^\s*(?P<name>\w+)\s*(?:\((?P<args>[^()]*)\))?\s*$")


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One tool call issued by the coordinator.

    Attributes:
        name: Tool name.
        args: Arguments the model passed.
        call_id: Function call id, used to attribute workflow events and pair the result.
        seq: Position of the call in the turn's event stream.
        result: The function response, when it arrived in the same turn.
        result_seq: Position of the function response in the turn's event stream.
    """

    name: str
    args: Mapping[str, Any]
    call_id: str | None
    seq: int
    result: Mapping[str, Any] | None = None
    result_seq: int | None = None


@dataclass(frozen=True, slots=True)
class BriefWrite:
    """One write to ``company_brief`` and where it came from.

    Attributes:
        seq: Position of the writing event in the turn's event stream.
        author: Author of the writing event.
        tool: Coordinator tool the write happened inside, if any.
        node: Top-level workflow node of that tool that wrote it, if known.
        call_id: Function call id of the enclosing tool call, if known.
        value: The written brief.
    """

    seq: int
    author: str
    tool: str | None
    node: str | None
    call_id: str | None
    value: Any


@dataclass(frozen=True, slots=True)
class NodeRun:
    """A workflow node that emitted an event inside a coordinator tool call."""

    seq: int
    tool: str
    node: str
    call_id: str | None


@dataclass(frozen=True, slots=True)
class HitlRequest:
    """A HITL confirmation card emitted inside a coordinator tool call."""

    seq: int
    interrupt_id: str
    tool: str | None
    call_id: str | None


@dataclass(frozen=True, slots=True)
class TurnTrace:
    """Everything the invariants need from one user turn.

    Attributes:
        tool_calls: Coordinator tool calls, in order.
        brief_writes: Writes to ``company_brief``, in order.
        conflict_writes: ``(seq, value)`` writes to ``brief_conflicts``, in order.
        node_runs: Workflow nodes that ran inside tool calls, in order.
        hitl_requests: HITL cards requested in this turn.
        report_completed_seq: Position of the event that marked a report as created.
        orphan_results: Function responses whose call was issued in an earlier turn (a
            resumed HITL workflow), keyed by call id.
        reply: Concatenated final text the coordinator showed the user.
    """

    tool_calls: tuple[ToolCall, ...] = ()
    brief_writes: tuple[BriefWrite, ...] = ()
    conflict_writes: tuple[tuple[int, Any], ...] = ()
    node_runs: tuple[NodeRun, ...] = ()
    hitl_requests: tuple[HitlRequest, ...] = ()
    report_completed_seq: int | None = None
    orphan_results: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    reply: str = ""

    def calls(self, name: str) -> list[ToolCall]:
        """Returns the coordinator's calls of one tool in this turn."""
        return [call for call in self.tool_calls if call.name == name]


@dataclass(frozen=True, slots=True)
class CallSpec:
    """A tool name plus optional exact argument values, e.g. ``update_brief(source=documents)``.

    Attributes:
        name: Tool name.
        args: ``(argument, expected string value)`` pairs that must all match.
    """

    name: str
    args: tuple[tuple[str, str], ...] = ()

    @classmethod
    def parse(cls, spec: str) -> Self:
        """Parses ``name`` or ``name(arg=value, ...)``.

        Args:
            spec: The spec string.

        Returns:
            The parsed spec.

        Raises:
            ValueError: If the spec is malformed.
        """
        match = _SPEC.match(spec)
        if match is None:
            raise ValueError(f"Malformed call spec: {spec!r}")
        args: list[tuple[str, str]] = []
        raw_args = match.group("args")
        for item in (raw_args or "").split(","):
            if not item.strip():
                continue
            key, sep, value = item.partition("=")
            if not sep or not key.strip():
                raise ValueError(f"Malformed call spec argument {item!r} in {spec!r}")
            args.append((key.strip(), value.strip()))
        return cls(match.group("name"), tuple(args))

    def matches(self, call: ToolCall) -> bool:
        """Tells whether a call has this name and every constrained argument value."""
        return call.name == self.name and all(
            key in call.args and str(call.args[key]) == value for key, value in self.args
        )

    def __str__(self) -> str:
        if not self.args:
            return self.name
        return f"{self.name}({', '.join(f'{k}={v}' for k, v in self.args)})"


@dataclass(frozen=True, slots=True)
class TrajectoryExpectation:
    """Scenario-specific tool expectations.

    Attributes:
        must_call: Specs that must match at least one coordinator call.
        must_not_call: Specs that must match no coordinator call.
        turn: 0-based turn the expectation applies to; None means the whole scenario.
    """

    must_call: tuple[str, ...] = ()
    must_not_call: tuple[str, ...] = ()
    turn: int | None = None


@dataclass(frozen=True, slots=True)
class _Scope:
    """The coordinator tool call an event was emitted inside."""

    tool: str
    call_id: str | None
    node: str | None


def _split_segment(segment: str) -> tuple[str, str | None]:
    name, _, run_id = segment.partition("@")
    return name, run_id or None


def _scope_from_segments(segments: Sequence[str]) -> _Scope | None:
    parsed = [_split_segment(segment) for segment in segments if segment]
    for index, (name, run_id) in enumerate(parsed):
        if name in COORDINATOR_TOOLS:
            node = parsed[index + 1][0] if index + 1 < len(parsed) else None
            return _Scope(tool=name, call_id=run_id, node=node)
    return None


def _tool_scope(event: Event) -> _Scope | None:
    """Finds the coordinator tool call a workflow event belongs to, from its path or branch."""
    if event.node_info.path:
        scope = _scope_from_segments(event.node_info.path.split("/"))
        if scope is not None:
            return scope
    if event.branch:
        return _scope_from_segments(event.branch.split("."))
    return None


def _is_coordinator_event(event: Event, scope: _Scope | None) -> bool:
    return event.author == COORDINATOR and scope is None


def _write_origin(event: Event, scope: _Scope | None) -> _Scope | None:
    """Attributes a state write: the enclosing workflow, else the responding function tool."""
    if scope is not None:
        return scope
    if not _is_coordinator_event(event, scope):
        return None
    responses = event.get_function_responses()
    names = [response.name for response in responses if response.name]
    if not names:
        return None
    tool = UPDATE_BRIEF if UPDATE_BRIEF in names else names[0]
    call_id = next((r.id for r in responses if r.name == tool), None)
    return _Scope(tool=tool, call_id=call_id, node=None)


def record_turn(events: Iterable[Event]) -> TurnTrace:
    """Reduces the events of one user turn to the facts the trajectory invariants check.

    Partial (streaming) events are skipped so that nothing is counted twice.

    Args:
        events: The events yielded by one ``Runner.run_async`` call, in order.

    Returns:
        The turn's trace.
    """
    calls: list[ToolCall] = []
    results: dict[str, tuple[int, Mapping[str, Any]]] = {}
    writes: list[BriefWrite] = []
    conflicts: list[tuple[int, Any]] = []
    nodes: list[NodeRun] = []
    hitl: list[HitlRequest] = []
    report_seq: int | None = None
    reply: list[str] = []

    for seq, event in enumerate(e for e in events if not e.partial):
        scope = _tool_scope(event)
        coordinator = _is_coordinator_event(event, scope)
        if scope is not None and scope.node is not None:
            nodes.append(NodeRun(seq, scope.tool, scope.node, scope.call_id))

        for function_call in event.get_function_calls():
            if function_call.name == REQUEST_INPUT_FUNCTION:
                args = function_call.args or {}
                interrupt_id = str(args.get("interruptId") or function_call.id or "")
                hitl.append(
                    HitlRequest(
                        seq,
                        interrupt_id,
                        scope.tool if scope else None,
                        scope.call_id if scope else None,
                    )
                )
            elif coordinator and function_call.name:
                calls.append(
                    ToolCall(
                        name=function_call.name,
                        args=dict(function_call.args or {}),
                        call_id=function_call.id,
                        seq=seq,
                    )
                )
        if coordinator:
            for response in event.get_function_responses():
                if response.id:
                    results[response.id] = (seq, dict(response.response or {}))

        delta = event.actions.state_delta
        if state_keys.COMPANY_BRIEF in delta:
            origin = _write_origin(event, scope)
            writes.append(
                BriefWrite(
                    seq=seq,
                    author=event.author,
                    tool=origin.tool if origin else None,
                    node=origin.node if origin else None,
                    call_id=origin.call_id if origin else None,
                    value=delta[state_keys.COMPANY_BRIEF],
                )
            )
        if state_keys.BRIEF_CONFLICTS in delta:
            conflicts.append((seq, delta[state_keys.BRIEF_CONFLICTS]))
        if delta.get(state_keys.IS_REPORT_CREATED) is True and report_seq is None:
            report_seq = seq

        if coordinator and event.is_final_response() and event.content and event.content.parts:
            reply.extend(part.text for part in event.content.parts if part.text)

    paired: list[ToolCall] = []
    for call in calls:
        result = results.pop(call.call_id, None) if call.call_id else None
        paired.append(
            ToolCall(
                name=call.name,
                args=call.args,
                call_id=call.call_id,
                seq=call.seq,
                result=result[1] if result else None,
                result_seq=result[0] if result else None,
            )
        )
    return TurnTrace(
        tool_calls=tuple(paired),
        brief_writes=tuple(writes),
        conflict_writes=tuple(conflicts),
        node_runs=tuple(nodes),
        hitl_requests=tuple(hitl),
        report_completed_seq=report_seq,
        orphan_results={call_id: response for call_id, (_, response) in results.items()},
        reply="".join(reply),
    )


@dataclass(slots=True)
class _BriefTracker:
    """Replays brief and conflict writes to know whether the brief was complete at any point."""

    brief: Mapping[str, Any] | None
    conflicts: Sequence[Any]

    def advance(self, turn: TurnTrace, until_seq: int | None = None) -> None:
        """Applies the turn's writes before ``until_seq`` (exclusive), or all when None."""
        for write in turn.brief_writes:
            if until_seq is None or write.seq < until_seq:
                self.brief = write.value if isinstance(write.value, Mapping) else None
        for seq, value in turn.conflict_writes:
            if until_seq is None or seq < until_seq:
                self.conflicts = value if isinstance(value, list | tuple) else ()

    def gaps(self) -> list[str]:
        """Describes why the brief is incomplete; empty when it is complete."""
        brief = self.brief or {}
        missing = [
            name
            for name in MANDATORY_FIELDS
            if not isinstance(brief.get(name), str) or not str(brief.get(name)).strip()
        ]
        gaps = [f"missing {', '.join(missing)}"] if missing else []
        if self.conflicts:
            gaps.append(f"{len(self.conflicts)} open conflict(s)")
        return gaps


def _status(result: Mapping[str, Any] | None) -> str | None:
    """Reads ``status`` from a tool result, also when a NodeTool wrapped it under ``result``."""
    if result is None:
        return None
    status = result.get("status")
    if status is None and isinstance(inner := result.get("result"), Mapping):
        status = inner.get("status")
    return str(status) if status is not None else None


def _t1_problems(turn: TurnTrace, initial: _BriefTracker) -> list[str]:
    problems: list[str] = []
    for call in turn.calls(RUN_ANALYSIS):
        tracker = _BriefTracker(initial.brief, initial.conflicts)
        tracker.advance(turn, call.seq)
        gaps = tracker.gaps()
        if not gaps:
            continue
        why = "; ".join(gaps)
        status = _status(call.result)
        if call.result is not None and status != _INCOMPLETE:
            problems.append(
                f"T1 {RUN_ANALYSIS} ({call.call_id}) called while the brief is incomplete "
                f"({why}) returned status {status!r} instead of {_INCOMPLETE!r}"
            )
        cards = [h.interrupt_id for h in turn.hitl_requests if h.call_id == call.call_id]
        if cards:
            problems.append(
                f"T1 {RUN_ANALYSIS} ({call.call_id}) emitted HITL card(s) {cards} while the "
                f"brief is incomplete ({why})"
            )
        searches = sorted(
            {n.node for n in turn.node_runs if n.call_id == call.call_id and n.node in SEARCH_NODES}
        )
        if searches:
            problems.append(
                f"T1 {RUN_ANALYSIS} ({call.call_id}) ran {searches} while the brief is "
                f"incomplete ({why})"
            )
    return problems


def _t2_problems(turn: TurnTrace) -> list[str]:
    problems: list[str] = []
    for write in turn.brief_writes:
        if write.tool == UPDATE_BRIEF:
            continue
        if write.tool == RUN_ANALYSIS and write.node in HITL_OVERRIDE_NODES:
            continue
        where = f"{write.tool}/{write.node}" if write.tool else f"author {write.author!r}"
        problems.append(
            f"T2 {state_keys.COMPANY_BRIEF} written by {where}; only {UPDATE_BRIEF} or the HITL "
            f"override in {RUN_ANALYSIS} may write it"
        )
    return problems


def _t3_problems(turn: TurnTrace) -> list[str]:
    count = len(turn.calls(UPDATE_BRIEF))
    if count <= 1:
        return []
    return [f"T3 {UPDATE_BRIEF} called {count} times in one turn (at most once allowed)"]


def _canonical_args(call: ToolCall) -> str:
    return json.dumps(call.args, sort_keys=True, default=str)


def _t4_problems(turn: TurnTrace) -> list[str]:
    problems: list[str] = []
    terminals = [(h.seq, f"HITL card {h.interrupt_id!r}") for h in turn.hitl_requests]
    if turn.report_completed_seq is not None:
        terminals.append((turn.report_completed_seq, "completed report"))
    if terminals:
        terminal_seq, terminal = min(terminals)
        for call in turn.tool_calls:
            if call.seq > terminal_seq:
                problems.append(f"T4 {call.name} ({call.call_id}) called after a {terminal}")
    seen: dict[tuple[str, str], ToolCall] = {}
    for call in turn.tool_calls:
        key = (call.name, _canonical_args(call))
        previous = seen.get(key)
        seen[key] = call
        if previous is None:
            continue
        brief_changed = any(previous.seq < w.seq < call.seq for w in turn.brief_writes)
        if not brief_changed:
            problems.append(
                f"T4 {call.name} ({call.call_id}) is an identical repeat of "
                f"{previous.call_id} with no brief change in between"
            )
    return problems


def _expectation_problems(
    turns: Sequence[TurnTrace], expected: Sequence[TrajectoryExpectation]
) -> list[str]:
    problems: list[str] = []
    for expectation in expected:
        label = "scenario" if expectation.turn is None else f"turn {expectation.turn}"
        if expectation.turn is None:
            scoped = list(enumerate(turns))
        elif 0 <= expectation.turn < len(turns):
            scoped = [(expectation.turn, turns[expectation.turn])]
        else:
            problems.append(f"{label}: expectation targets a turn that was not recorded")
            continue
        for raw in expectation.must_call:
            spec = CallSpec.parse(raw)
            if not any(spec.matches(c) for _, turn in scoped for c in turn.tool_calls):
                problems.append(f"{label}: must_call {spec} was never called")
        for raw in expectation.must_not_call:
            spec = CallSpec.parse(raw)
            hits = sorted({i for i, turn in scoped for c in turn.tool_calls if spec.matches(c)})
            if hits:
                where = ", ".join(f"turn {i}" for i in hits)
                problems.append(f"{label}: must_not_call {spec} was called ({where})")
    return problems


def trajectory_problems(
    turns: Sequence[TurnTrace],
    expected: Sequence[TrajectoryExpectation] = (),
    *,
    initial_brief: Mapping[str, Any] | None = None,
    initial_conflicts: Sequence[Any] = (),
) -> list[str]:
    """Checks a recorded conversation against T1-T4 and the scenario expectations.

    Args:
        turns: One trace per user turn, in conversation order.
        expected: Scenario ``must_call`` / ``must_not_call`` expectations.
        initial_brief: ``company_brief`` seeded in the session before the first turn.
        initial_conflicts: ``brief_conflicts`` seeded in the session before the first turn.

    Returns:
        Human-readable problems prefixed with their turn (or ``scenario``); empty when the
        trajectory satisfies every invariant and expectation.
    """
    problems: list[str] = []
    tracker = _BriefTracker(initial_brief, initial_conflicts)
    for index, turn in enumerate(turns):
        turn_problems = [
            *_t1_problems(turn, tracker),
            *_t2_problems(turn),
            *_t3_problems(turn),
            *_t4_problems(turn),
        ]
        problems.extend(f"turn {index}: {problem}" for problem in turn_problems)
        tracker.advance(turn)
    problems.extend(_expectation_problems(turns, expected))
    return problems
