"""Unit tests for the T1-T4 trajectory invariants used by the full-app evals and replays."""

from typing import Any

import pytest
from google.adk.events import Event, EventActions
from google.adk.events.event import NodeInfo
from google.genai import types

from tests.eval.trajectory import (
    COORDINATOR,
    HITL_OVERRIDE_NODES,
    RUN_ANALYSIS,
    UPDATE_BRIEF,
    CallSpec,
    TrajectoryExpectation,
    record_turn,
    trajectory_problems,
)

COMPLETE = {"company_name": "Acme Corp", "time_span": "FY2025", "region": "Europe"}
PARTIAL = {"company_name": "Acme Corp", "time_span": None, "region": None}
HITL_NODE = next(iter(HITL_OVERRIDE_NODES))


def _call(name: str, call_id: str, **args: Any) -> Event:
    """A coordinator model turn that calls one tool."""
    return Event(
        author=COORDINATOR,
        invocation_id="inv",
        node_info=NodeInfo(path=f"{COORDINATOR}@1"),
        content=types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(name=name, args=args, id=call_id))],
        ),
    )


def _response(
    name: str, call_id: str, response: dict[str, Any], state: dict[str, Any] | None = None
) -> Event:
    """The coordinator-side function response of a tool call."""
    return Event(
        author=COORDINATOR,
        invocation_id="inv",
        node_info=NodeInfo(path=f"{COORDINATOR}@1"),
        content=types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        name=name, id=call_id, response=response
                    )
                )
            ],
        ),
        actions=EventActions(state_delta=state or {}),
    )


def _inner(
    tool: str,
    call_id: str,
    node: str,
    *,
    state: dict[str, Any] | None = None,
    author: str | None = None,
) -> Event:
    """An event emitted by a node of a workflow running inside a tool call."""
    return Event(
        author=author or tool,
        invocation_id="inv",
        branch=f"{tool}@{call_id}",
        node_info=NodeInfo(path=f"{COORDINATOR}@1/{tool}@{call_id}/{node}@1"),
        actions=EventActions(state_delta=state or {}),
    )


def _hitl(call_id: str, interrupt_id: str) -> Event:
    """The HITL confirmation card requested by the analysis workflow."""
    event = _inner(RUN_ANALYSIS, call_id, HITL_NODE)
    event.content = types.Content(
        role="model",
        parts=[
            types.Part(
                function_call=types.FunctionCall(
                    name="adk_request_input",
                    args={"interruptId": interrupt_id, "payload": COMPLETE},
                    id=interrupt_id,
                )
            )
        ],
    )
    return event


def _reply(text: str, *, partial: bool = False) -> Event:
    """A conversational coordinator reply."""
    return Event(
        author=COORDINATOR,
        invocation_id="inv",
        node_info=NodeInfo(path=f"{COORDINATOR}@1"),
        partial=partial,
        content=types.Content(role="model", parts=[types.Part.from_text(text=text)]),
    )


def _update_brief_turn(
    call_id: str, brief: dict[str, Any], source: str = "documents"
) -> list[Event]:
    """A complete update_brief round trip that writes ``brief``."""
    return [
        _call(UPDATE_BRIEF, call_id, source=source),
        _inner(UPDATE_BRIEF, call_id, "apply_extraction", state={"company_brief": brief}),
        _response(UPDATE_BRIEF, call_id, {"stage": "ready"}),
    ]


def _approved_run(call_id: str) -> list[Event]:
    """A resumed analysis that runs the searches and saves the report."""
    return [
        _inner(RUN_ANALYSIS, call_id, "run_web_search"),
        _inner(RUN_ANALYSIS, call_id, "run_internal_search"),
        _inner(
            RUN_ANALYSIS,
            call_id,
            "save_report_to_db",
            state={"is_report_created": True, "report_markdown": "# Report"},
        ),
        _response(RUN_ANALYSIS, call_id, {"result": "# Report"}),
    ]


# --------------------------------------------------------------------------- record_turn


def test_record_turn_captures_calls_results_writes_hitl_and_reply() -> None:
    events = [
        _reply("Work", partial=True),
        *_update_brief_turn("c1", COMPLETE),
        _call(RUN_ANALYSIS, "c2", reason="first run"),
        _hitl("c2", "validate_captured_brief_1"),
        _reply("Please confirm the card."),
    ]

    turn = record_turn(events)

    assert [(c.name, dict(c.args), c.call_id) for c in turn.tool_calls] == [
        (UPDATE_BRIEF, {"source": "documents"}, "c1"),
        (RUN_ANALYSIS, {"reason": "first run"}, "c2"),
    ]
    assert turn.tool_calls[0].result == {"stage": "ready"}
    assert turn.tool_calls[1].result is None
    assert [(w.tool, w.node, w.call_id, w.value) for w in turn.brief_writes] == [
        (UPDATE_BRIEF, "apply_extraction", "c1", COMPLETE)
    ]
    assert [(h.interrupt_id, h.tool, h.call_id) for h in turn.hitl_requests] == [
        ("validate_captured_brief_1", RUN_ANALYSIS, "c2")
    ]
    assert turn.reply == "Please confirm the card."
    assert turn.report_completed_seq is None
    assert turn.calls(UPDATE_BRIEF) == [turn.tool_calls[0]]


def test_record_turn_records_nodes_and_report_completion() -> None:
    turn = record_turn(_approved_run("c1"))

    assert [(n.tool, n.node) for n in turn.node_runs] == [
        (RUN_ANALYSIS, "run_web_search"),
        (RUN_ANALYSIS, "run_internal_search"),
        (RUN_ANALYSIS, "save_report_to_db"),
    ]
    assert turn.report_completed_seq is not None
    # The analysis result arrives in this resumed turn without a matching call.
    assert turn.tool_calls == ()
    assert turn.orphan_results == {"c1": {"result": "# Report"}}


def test_record_turn_attributes_events_with_only_a_branch() -> None:
    event = Event(
        author=RUN_ANALYSIS,
        branch=f"{RUN_ANALYSIS}@c9.run_web_search@1",
        actions=EventActions(state_delta={"company_brief": COMPLETE}),
    )

    (write,) = record_turn([event]).brief_writes

    assert (write.tool, write.call_id, write.node) == (RUN_ANALYSIS, "c9", "run_web_search")


def test_record_turn_attributes_function_tool_state_writes_to_the_tool() -> None:
    events = [
        _call(UPDATE_BRIEF, "c1", source="message"),
        _response(UPDATE_BRIEF, "c1", {"stage": "ready"}, state={"company_brief": COMPLETE}),
    ]

    (write,) = record_turn(events).brief_writes

    assert (write.author, write.tool, write.node) == (COORDINATOR, UPDATE_BRIEF, None)


def test_record_turn_ignores_function_calls_from_inner_agents() -> None:
    inner_call = _call("transfer_to_agent", "x1")
    inner_call.author = "brief_extractor"
    inner_call.node_info = NodeInfo(path=f"{COORDINATOR}@1/{UPDATE_BRIEF}@c1/brief_extractor@1")

    assert record_turn([inner_call]).tool_calls == ()


# --------------------------------------------------------------------------- T1


def test_t1_incomplete_guard_without_hitl_is_clean() -> None:
    turn = record_turn(
        [
            _call(RUN_ANALYSIS, "c1"),
            _response(RUN_ANALYSIS, "c1", {"status": "incomplete", "missing_fields": ["region"]}),
            _reply("I still need the region."),
        ]
    )

    assert trajectory_problems([turn], initial_brief=PARTIAL) == []


def test_t1_hitl_card_while_incomplete_is_flagged() -> None:
    turn = record_turn([_call(RUN_ANALYSIS, "c1"), _hitl("c1", "validate_captured_brief_1")])

    problems = trajectory_problems([turn], initial_brief=PARTIAL)

    assert len(problems) == 1
    assert problems[0].startswith("turn 0: T1")
    assert "HITL" in problems[0]
    assert "region" in problems[0] and "time_span" in problems[0]


def test_t1_search_while_incomplete_is_flagged() -> None:
    turn = record_turn([_call(RUN_ANALYSIS, "c1"), *_approved_run("c1")])

    problems = trajectory_problems([turn])

    assert any(p.startswith("turn 0: T1") and "run_web_search" in p for p in problems)
    assert any(p.startswith("turn 0: T1") and "status" in p for p in problems)


@pytest.mark.parametrize(
    "result",
    [{"status": "ready"}, {"result": {"status": "ready"}}, {"result": "# Report"}],
)
def test_t1_non_incomplete_status_while_incomplete_is_flagged(result: dict[str, Any]) -> None:
    turn = record_turn([_call(RUN_ANALYSIS, "c1"), _response(RUN_ANALYSIS, "c1", result)])

    (problem,) = trajectory_problems([turn], initial_brief=PARTIAL)

    assert problem.startswith("turn 0: T1") and "'incomplete'" in problem


def test_t1_wrapped_incomplete_status_is_accepted() -> None:
    turn = record_turn(
        [
            _call(RUN_ANALYSIS, "c1"),
            _response(RUN_ANALYSIS, "c1", {"result": {"status": "incomplete"}}),
        ]
    )

    assert trajectory_problems([turn]) == []


def test_t1_brief_completed_earlier_in_the_turn_allows_the_card() -> None:
    turn = record_turn(
        [
            *_update_brief_turn("c1", COMPLETE),
            _call(RUN_ANALYSIS, "c2"),
            _hitl("c2", "validate_captured_brief_1"),
        ]
    )

    assert trajectory_problems([turn]) == []


def test_t1_brief_state_carries_across_turns() -> None:
    turns = [
        record_turn(_update_brief_turn("c1", COMPLETE)),
        record_turn([_call(RUN_ANALYSIS, "c2"), _hitl("c2", "validate_captured_brief_1")]),
        record_turn(_approved_run("c2")),
    ]

    assert trajectory_problems(turns) == []


def test_t1_open_conflict_makes_the_brief_incomplete() -> None:
    conflict = [{"field": "time_span", "candidates": ["FY2024", "FY2025"]}]
    turn = record_turn(
        [
            _call(UPDATE_BRIEF, "c1", source="documents"),
            _inner(
                UPDATE_BRIEF,
                "c1",
                "apply_extraction",
                state={"company_brief": COMPLETE, "brief_conflicts": conflict},
            ),
            _response(UPDATE_BRIEF, "c1", {"stage": "conflict"}),
            _call(RUN_ANALYSIS, "c2"),
            _hitl("c2", "validate_captured_brief_1"),
        ]
    )

    (problem,) = trajectory_problems([turn])

    assert problem.startswith("turn 0: T1") and "conflict" in problem


def test_t1_resolved_conflict_restores_completeness() -> None:
    turns = [
        record_turn(
            [_inner(UPDATE_BRIEF, "c1", "apply_extraction", state={"brief_conflicts": []})]
        ),
        record_turn([_call(RUN_ANALYSIS, "c2"), _hitl("c2", "validate_captured_brief_1")]),
    ]

    assert trajectory_problems(turns, initial_brief=COMPLETE) == []


# --------------------------------------------------------------------------- T2


def test_t2_writes_from_update_brief_and_hitl_override_are_allowed() -> None:
    edited = {**COMPLETE, "region": "Asia"}
    turns = [
        record_turn(_update_brief_turn("c1", COMPLETE)),
        record_turn([_call(RUN_ANALYSIS, "c2"), _hitl("c2", "validate_captured_brief_1")]),
        record_turn([_inner(RUN_ANALYSIS, "c2", HITL_NODE, state={"company_brief": edited})]),
    ]

    assert trajectory_problems(turns) == []


@pytest.mark.parametrize(
    "event",
    [
        _inner(RUN_ANALYSIS, "c1", "save_report_to_db", state={"company_brief": COMPLETE}),
        _response("search_brief_documents", "c1", {}, state={"company_brief": COMPLETE}),
        Event(author="user", actions=EventActions(state_delta={"company_brief": COMPLETE})),
        _inner(
            "fetch_report_context",
            "c1",
            "lookup",
            state={"company_brief": COMPLETE},
            author="fetch_report_context",
        ),
    ],
)
def test_t2_writes_from_anywhere_else_are_flagged(event: Event) -> None:
    (problem,) = trajectory_problems([record_turn([event])], initial_brief=COMPLETE)

    assert problem.startswith("turn 0: T2")


# --------------------------------------------------------------------------- T3


def test_t3_update_brief_once_per_turn_is_clean() -> None:
    turns = [
        record_turn(_update_brief_turn("c1", PARTIAL)),
        record_turn(_update_brief_turn("c2", COMPLETE, source="message")),
    ]

    assert trajectory_problems(turns) == []


def test_t3_second_update_brief_in_a_turn_is_flagged() -> None:
    turn = record_turn(
        [*_update_brief_turn("c1", PARTIAL), *_update_brief_turn("c2", COMPLETE, "message")]
    )

    (problem,) = trajectory_problems([turn])

    assert problem.startswith("turn 0: T3") and "2" in problem


# --------------------------------------------------------------------------- T4


def test_t4_call_after_completed_report_is_flagged() -> None:
    turn = record_turn([*_approved_run("c1"), _call("fetch_report_context", "c2")])

    (problem,) = trajectory_problems([turn], initial_brief=COMPLETE)

    assert problem.startswith("turn 0: T4") and "fetch_report_context" in problem


def test_t4_call_after_hitl_card_is_flagged() -> None:
    turn = record_turn(
        [
            _call(RUN_ANALYSIS, "c1"),
            _hitl("c1", "validate_captured_brief_1"),
            _call("search_previous_reports", "c2", query="Acme"),
        ]
    )

    (problem,) = trajectory_problems([turn], initial_brief=COMPLETE)

    assert problem.startswith("turn 0: T4") and "search_previous_reports" in problem


def test_t4_identical_repeat_call_is_flagged() -> None:
    turn = record_turn(
        [
            _call("search_brief_documents", "c1", query="founder"),
            _response("search_brief_documents", "c1", {"passages": []}),
            _call("search_brief_documents", "c2", query="founder"),
            _response("search_brief_documents", "c2", {"passages": []}),
        ]
    )

    (problem,) = trajectory_problems([turn])

    assert problem.startswith("turn 0: T4") and "repeat" in problem


def test_t4_repeat_after_a_brief_change_or_with_new_args_is_clean() -> None:
    turn = record_turn(
        [
            _call("search_brief_documents", "c1", query="founder"),
            _call("search_brief_documents", "c2", query="revenue"),
            _call(RUN_ANALYSIS, "c3"),
            _response(RUN_ANALYSIS, "c3", {"status": "incomplete"}),
            *_update_brief_turn("c4", COMPLETE, "message"),
            _call(RUN_ANALYSIS, "c5"),
            _hitl("c5", "validate_captured_brief_1"),
        ]
    )

    assert trajectory_problems([turn]) == []


# ------------------------------------------------------------- must_call / must_not_call


def test_call_spec_parses_names_and_argument_constraints() -> None:
    assert CallSpec.parse("search_brief_documents") == CallSpec("search_brief_documents", ())
    assert CallSpec.parse(" update_brief( source = documents ) ") == CallSpec(
        "update_brief", (("source", "documents"),)
    )
    assert str(CallSpec.parse("update_brief(source=message)")) == "update_brief(source=message)"


@pytest.mark.parametrize("spec", ["", "update_brief(", "update_brief(source)", "a b"])
def test_call_spec_rejects_malformed_specs(spec: str) -> None:
    with pytest.raises(ValueError, match="call spec"):
        CallSpec.parse(spec)


def test_must_call_matches_name_and_arguments() -> None:
    turns = [record_turn(_update_brief_turn("c1", PARTIAL, source="documents"))]

    assert (
        trajectory_problems(
            turns, [TrajectoryExpectation(must_call=("update_brief(source=documents)",))]
        )
        == []
    )
    (problem,) = trajectory_problems(
        turns, [TrajectoryExpectation(must_call=("update_brief(source=message)",))]
    )
    assert problem == "scenario: must_call update_brief(source=message) was never called"


def test_must_not_call_and_turn_scoping() -> None:
    turns = [
        record_turn([_call("search_brief_documents", "c1", query="founder")]),
        record_turn(_update_brief_turn("c2", PARTIAL, source="message")),
    ]
    expected = [
        TrajectoryExpectation(turn=0, must_call=("search_brief_documents",)),
        TrajectoryExpectation(turn=0, must_not_call=(UPDATE_BRIEF,)),
        TrajectoryExpectation(turn=1, must_call=("search_brief_documents",)),
        TrajectoryExpectation(must_not_call=(RUN_ANALYSIS, "update_brief(source=message)")),
    ]

    assert trajectory_problems(turns, expected) == [
        "turn 1: must_call search_brief_documents was never called",
        "scenario: must_not_call update_brief(source=message) was called (turn 1)",
    ]


def test_expectation_for_a_missing_turn_is_reported() -> None:
    (problem,) = trajectory_problems([], [TrajectoryExpectation(turn=2, must_call=("x",))])

    assert problem == "turn 2: expectation targets a turn that was not recorded"
