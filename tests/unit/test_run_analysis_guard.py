"""Tests for the deterministic entry guard of ``run_company_health_analysis``."""

from typing import Any
from unittest.mock import MagicMock

import pytest
from google.adk import Event
from google.adk.agents.context import Context
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools.tool_context import ToolContext
from google.adk.workflow import START, Workflow

from company_health_analyst import state_keys as sk
from company_health_analyst.agent import app
from company_health_analyst.graph import PIPELINE_TOOL_NAME, skip_report_summarization
from company_health_analyst.schemas import ConflictDetail, FieldEvidence, RunAnalysisRequest
from company_health_analyst.workflows.run_analysis import (
    INCOMPLETE_STATUS,
    ROUTE_INCOMPLETE,
    ROUTE_READY,
    check_brief_ready,
    report_incomplete_brief,
    run_analysis_workflow,
)
from tests.scripted_llm import (
    COORDINATOR,
    SYNTHESIZER,
    function_responses,
    scripted_model,
    text,
    tool_call,
)

COMPLETE_BRIEF = {"company_name": "Acme Corp", "time_span": "FY2025", "region": "Europe"}


def _ctx(state: dict[str, Any]) -> MagicMock:
    ctx = MagicMock(spec=Context)
    ctx.state = state
    ctx.resume_inputs = {}
    return ctx


def _conflict() -> dict[str, Any]:
    return ConflictDetail(
        field="region",
        candidates=[
            FieldEvidence(value="Europe", quote="Europe", source="a.md"),
            FieldEvidence(value="Asia", quote="Asia", source="b.md"),
        ],
    ).model_dump()


def test_workflow_is_trigger_only_and_entered_at_the_guard() -> None:
    assert isinstance(run_analysis_workflow, Workflow)
    assert run_analysis_workflow.name == PIPELINE_TOOL_NAME
    assert run_analysis_workflow.input_schema is RunAnalysisRequest
    assert set(RunAnalysisRequest.model_fields) == {"reason"}
    graph = run_analysis_workflow.graph
    assert graph is not None
    entry = [e.to_node.name for e in graph.edges if e.from_node.name == START.name]
    assert entry == ["check_brief_ready"]
    routes = {
        (e.route, e.to_node.name) for e in graph.edges if e.from_node.name == "check_brief_ready"
    }
    assert routes == {
        (ROUTE_READY, "validate_intake_node"),
        (ROUTE_INCOMPLETE, "report_incomplete_brief"),
    }


@pytest.mark.asyncio
async def test_guard_blocks_missing_fields() -> None:
    ctx = _ctx({sk.COMPANY_BRIEF: {"company_name": "Acme Corp"}})
    event = await check_brief_ready(ctx)

    assert isinstance(event, Event)
    assert event.actions.route == ROUTE_INCOMPLETE
    assert event.output == {
        "status": INCOMPLETE_STATUS,
        "missing_fields": ["time_span", "region"],
        "conflicts": [],
    }


@pytest.mark.asyncio
async def test_guard_blocks_empty_state() -> None:
    event = await check_brief_ready(_ctx({}))
    assert event.actions.route == ROUTE_INCOMPLETE
    assert event.output["missing_fields"] == ["company_name", "time_span", "region"]


@pytest.mark.asyncio
async def test_guard_blocks_open_conflicts() -> None:
    ctx = _ctx(
        {
            sk.COMPANY_BRIEF: {**COMPLETE_BRIEF, "region": None},
            sk.BRIEF_CONFLICTS: [_conflict()],
        }
    )
    event = await check_brief_ready(ctx)

    assert event.actions.route == ROUTE_INCOMPLETE
    assert event.output["missing_fields"] == []
    assert event.output["conflicts"][0]["field"] == "region"


@pytest.mark.asyncio
async def test_guard_passes_complete_brief_to_confirmation() -> None:
    ctx = _ctx({sk.COMPANY_BRIEF: {**COMPLETE_BRIEF, "focus_notes": None}})
    event = await check_brief_ready(ctx)

    assert event.actions.route == ROUTE_READY
    assert event.output["company_name"] == "Acme Corp"


@pytest.mark.asyncio
async def test_report_incomplete_brief_passes_the_status_through() -> None:
    status = {"status": INCOMPLETE_STATUS, "missing_fields": ["region"], "conflicts": []}
    assert await report_incomplete_brief(status) == status


@pytest.mark.asyncio
async def test_coordinator_still_summarises_an_incomplete_result() -> None:
    """The coordinator must explain what is missing, so summarisation is not skipped."""
    tool = MagicMock()
    tool.name = PIPELINE_TOOL_NAME
    tool_context = MagicMock(spec=ToolContext)
    tool_context.actions = MagicMock()
    tool_context.actions.skip_summarization = None

    await skip_report_summarization(
        tool, {}, tool_context, {"status": INCOMPLETE_STATUS, "missing_fields": ["region"]}
    )
    assert tool_context.actions.skip_summarization is not True


@pytest.mark.asyncio
async def test_incomplete_brief_never_shows_a_card_or_searches() -> None:
    """End to end: the guard answers the tool call without HITL or search."""
    session_service = InMemorySessionService()
    session = await session_service.create_session(
        app_name="test_app", user_id="u", state={sk.COMPANY_BRIEF: {"company_name": "Acme Corp"}}
    )
    runner = Runner(app=app, app_name="test_app", session_service=session_service)

    with scripted_model() as fake:
        fake.scripts = {
            COORDINATOR: [
                tool_call(PIPELINE_TOOL_NAME, {"reason": "first run"}, "call_1"),
                text("I still need the timeframe and region."),
            ]
        }
        events = [
            event
            async for event in runner.run_async(
                new_message=text("Run the analysis", role="user"),
                user_id="u",
                session_id=session.id,
            )
        ]

        request_inputs = [
            part
            for event in events
            for part in (event.content.parts if event.content and event.content.parts else [])
            if part.function_call and part.function_call.name == "adk_request_input"
        ]
        assert request_inputs == []
        assert fake.calls(SYNTHESIZER) == []

        [result] = function_responses(fake.requests_for(COORDINATOR)[-1], PIPELINE_TOOL_NAME)
        assert result["status"] == INCOMPLETE_STATUS
        assert result["missing_fields"] == ["time_span", "region"]

    stored = await session_service.get_session(
        app_name="test_app", user_id="u", session_id=session.id
    )
    assert stored is not None
    assert stored.state.get(sk.SEARCH_RESULTS) is None
    assert stored.state.get(sk.VALIDATION_CYCLES) is None
