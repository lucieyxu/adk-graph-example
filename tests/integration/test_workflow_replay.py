"""Replay tests for the coordinator driving both workflows as tools.

Every model is replaced with a scripted fake so the real ADK flow runs: the coordinator's
function calls are genuinely dispatched to the ``update_brief`` and
``run_company_health_analysis`` ``NodeTool``s, the graphs execute, the brief specialists'
structured output is verified verbatim, and the human-in-the-loop interrupt propagates back
out through the tool boundary. Only model calls are faked, never the orchestration.

Every turn is also recorded with :func:`tests.eval.trajectory.record_turn`, and each scenario
ends by asserting the T1-T4 trajectory invariants (plus scenario ``must_call`` /
``must_not_call`` expectations) hold for the whole conversation.
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import pytest
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.artifacts import InMemoryArtifactService
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService, Session
from google.genai import types
from pydantic import BaseModel

from company_health_analyst import state_keys as sk
from company_health_analyst.agent import app
from company_health_analyst.graph import PIPELINE_TOOL_NAME, UPDATE_BRIEF_TOOL_NAME
from company_health_analyst.services import document_service
from company_health_analyst.services.document_service import Passage, PassageCandidates
from tests.eval.trajectory import (
    SEARCH_BRIEF_DOCUMENTS,
    TrajectoryExpectation,
    TurnTrace,
    record_turn,
    trajectory_problems,
)
from tests.scripted_llm import (
    COORDINATOR,
    DEFAULT_REPORT_TEXT,
    EDITOR,
    EXTRACTOR,
    ScriptedLlm,
    function_responses,
    hitl_response,
    json_reply,
    request_text,
    scripted_model,
    text,
    tool_call,
)

REPORT_TEXT = DEFAULT_REPORT_TEXT

EDIT_AND_LAUNCH = ("update_brief(source=message)", PIPELINE_TOOL_NAME)
"""A typed brief change followed by a (re)launch of the analysis."""
BRIEF_TOOLS = (UPDATE_BRIEF_TOOL_NAME, PIPELINE_TOOL_NAME)
"""Tools a pure question turn must not call."""

BRIEF_FILE = "acme_brief.md"
BRIEF_DOCUMENT = (
    "# Analysis brief\n\n"
    "Client: Acme Corp\n"
    "Analysis period: FY2025\n\n"
    "Background: Acme Corp was founded in 2011 by Jane Roe and makes industrial sensors.\n"
)
"""An uploaded brief that names the company and period but not the region."""


@dataclass
class Harness:
    """The real app on in-memory services, the scripted model, and the recorded turns."""

    runner: Runner
    session_service: InMemorySessionService
    session: Session
    fake: ScriptedLlm
    turns: list[TurnTrace] = field(default_factory=list)

    def problems(self, *expected: TrajectoryExpectation) -> list[str]:
        """Checks every recorded turn against T1-T4 and the given expectations."""
        return trajectory_problems(self.turns, expected)


class FakeGenerator:
    """Scripted structured generator standing in for the document reader's model."""

    def __init__(self, *responses: BaseModel) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []

    async def generate[T: BaseModel](self, prompt: str, schema: type[T]) -> T:
        self.prompts.append(prompt)
        response = self.responses.pop(0)
        assert isinstance(response, schema)
        return response


def _ev(value: str, quote: str | None = None) -> dict[str, str]:
    """Evidence quoted from the user's typed message."""
    return {"value": value, "quote": quote or value, "source": "message"}


def _update_brief(call_id: str) -> types.Content:
    return tool_call(UPDATE_BRIEF_TOOL_NAME, {"source": "message"}, call_id)


def _run_analysis(call_id: str) -> types.Content:
    return tool_call(PIPELINE_TOOL_NAME, {"reason": "run"}, call_id)


def _doc_ev(value: str, quote: str | None = None) -> dict[str, str]:
    """Evidence quoted from the uploaded brief."""
    return {"value": value, "quote": quote or value, "source": BRIEF_FILE}


def _upload(message: str) -> types.Content:
    """A user turn that attaches the brief, as the web UI's file upload does."""
    blob = types.Blob(
        mime_type="text/markdown", data=BRIEF_DOCUMENT.encode("utf-8"), display_name=BRIEF_FILE
    )
    return types.Content(
        role="user", parts=[types.Part(inline_data=blob), types.Part.from_text(text=message)]
    )


def _extracted(**fields: dict[str, str]) -> types.Content:
    """The extractor's JSON output: one grounded candidate per given field."""
    return json_reply({name: [evidence] for name, evidence in fields.items()})


def _patched(**fields: dict[str, str]) -> types.Content:
    """The editor's JSON output: a patch of the given fields."""
    return json_reply(dict(fields))


async def _run(harness: Harness, message: types.Content) -> list[Event]:
    """Drives one turn, records its trajectory and returns its events."""
    events = [
        event
        async for event in harness.runner.run_async(
            new_message=message,
            user_id="test_user",
            session_id=harness.session.id,
            run_config=RunConfig(streaming_mode=StreamingMode.SSE),
        )
    ]
    harness.turns.append(record_turn(events))
    return events


async def _state(harness: Harness) -> dict[str, Any]:
    """Returns the persisted session state."""
    stored = await harness.session_service.get_session(
        app_name="test_app", user_id="test_user", session_id=harness.session.id
    )
    assert stored is not None
    return stored.state


def _interrupt_ids(events: list[Event]) -> list[str]:
    """Extracts the interrupt IDs of any HITL requests emitted in these events."""
    ids = []
    for event in events:
        for part in event.content.parts if event.content and event.content.parts else []:
            if part.function_call and part.function_call.name == "adk_request_input":
                ids.append((part.function_call.args or {}).get("interruptId"))
    return ids


def _texts(events: list[Event]) -> str:
    """Concatenates all model text emitted in these events."""
    return " ".join(
        part.text
        for event in events
        for part in (event.content.parts if event.content and event.content.parts else [])
        if part.text
    )


@pytest.fixture(name="harness")
def _harness() -> Iterator[Harness]:
    """Provides a runner, session service, session and the scripted model."""
    session_service = InMemorySessionService()
    session = session_service.create_session_sync(user_id="test_user", app_name="test_app")
    runner = Runner(
        app=app,
        session_service=session_service,
        app_name="test_app",
        artifact_service=InMemoryArtifactService(),
    )
    with scripted_model() as fake:
        yield Harness(runner, session_service, session, fake)


async def _capture_and_launch(harness: Harness, message: str, call_id: str = "1") -> list[Event]:
    """One turn in which the coordinator records a full brief and launches the analysis."""
    fake = harness.fake
    fake.scripts.setdefault(COORDINATOR, []).extend(
        [_update_brief(f"ub_{call_id}"), _run_analysis(f"ra_{call_id}")]
    )
    fake.scripts.setdefault(EXTRACTOR, []).append(
        _extracted(
            company_name=_ev("Acme Corp"),
            time_span=_ev("Q1 2026"),
            region=_ev("US"),
        )
    )
    return await _run(harness, text(message, role="user"))


@pytest.mark.asyncio
async def test_coordinator_captures_brief_then_invokes_pipeline(harness: Harness) -> None:
    """Verifies multi-turn intake through update_brief, HITL gating, and report creation."""
    fake = harness.fake
    fake.scripts = {
        COORDINATOR: [
            text("Hello! I can analyze company financial health. Which company?"),
            _update_brief("ub_1"),
            text("Captured Acme Corp. What timeframe and region should I focus on?"),
            _update_brief("ub_2"),
            _run_analysis("ra_1"),
        ],
        EXTRACTOR: [
            _extracted(company_name=_ev("Acme Corp")),
            _extracted(time_span=_ev("FY2025"), region=_ev("Europe")),
        ],
    }

    events1 = await _run(harness, text("Hi! What can you do?", role="user"))
    assert "analyze company financial health" in _texts(events1)

    events2 = await _run(harness, text("Analyze Acme Corp", role="user"))
    assert "Captured Acme Corp" in _texts(events2)
    [status] = function_responses(fake.requests_for(COORDINATOR)[-1], UPDATE_BRIEF_TOOL_NAME)
    assert status["stage"] == "intake"
    assert status["missing_fields"] == ["time_span", "region"]

    mid = await _state(harness)
    assert mid[sk.COMPANY_BRIEF]["company_name"] == "Acme Corp"
    assert mid.get(sk.IS_REPORT_CREATED) is not True

    # Third turn supplies the rest: the brief completes and the pipeline halts at the
    # human validation gate before doing any work.
    events3 = await _run(harness, text("Europe, for FY2025", role="user"))
    assert _interrupt_ids(events3) == ["validate_captured_brief_1"]

    pre = await _state(harness)
    assert pre.get(sk.IS_REPORT_CREATED) is not True
    assert pre.get(sk.SEARCH_RESULTS) is None
    assert pre[sk.AWAITING_CONFIRMATION] is True
    assert pre[sk.BRIEF_VERSION] == 2

    # Human confirms: the graph resumes inside the same tool call and runs to completion.
    events4 = await _run(harness, hitl_response("validate_captured_brief_1", cancel=False))
    assert REPORT_TEXT in _texts(events4)

    final = await _state(harness)
    assert final[sk.IS_REPORT_CREATED] is True
    assert final[sk.COMPANY_BRIEF]["company_name"] == "Acme Corp"
    assert final[sk.COMPANY_BRIEF]["region"] == "Europe"
    assert final[sk.VALIDATION_CYCLES] == 1
    assert final[sk.AWAITING_CONFIRMATION] is False
    assert final[sk.REPORT_MARKDOWN] == REPORT_TEXT
    assert final[sk.SEARCH_RESULTS]["web"]
    assert final[sk.SEARCH_RESULTS]["internal"]
    assert not [key for key in final if key.startswith("temp:")]
    assert (
        harness.problems(
            TrajectoryExpectation(turn=0, must_not_call=BRIEF_TOOLS),
            TrajectoryExpectation(turn=2, must_call=EDIT_AND_LAUNCH),
        )
        == []
    )


@pytest.mark.asyncio
async def test_incomplete_brief_is_reported_without_a_form(harness: Harness) -> None:
    """Verifies the guard: running with a missing field shows no card and searches nothing."""
    fake = harness.fake
    fake.scripts = {
        COORDINATOR: [_update_brief("ub_1"), _run_analysis("ra_1"), text("Which region?")],
        EXTRACTOR: [_extracted(company_name=_ev("Acme Corp"), time_span=_ev("FY2025"))],
    }

    events = await _run(harness, text("Run Acme Corp for FY2025", role="user"))

    assert _interrupt_ids(events) == []
    assert "Which region?" in _texts(events)
    [result] = function_responses(fake.requests_for(COORDINATOR)[-1], PIPELINE_TOOL_NAME)
    assert result == {"status": "incomplete", "missing_fields": ["region"], "conflicts": []}
    final = await _state(harness)
    assert final.get(sk.SEARCH_RESULTS) is None
    assert final.get(sk.VALIDATION_CYCLES) is None
    # T1: the guard answered "incomplete" without a card or a search.
    assert harness.problems(TrajectoryExpectation(must_call=(PIPELINE_TOOL_NAME,))) == []


@pytest.mark.asyncio
async def test_hallucinated_value_never_reaches_the_brief(harness: Harness) -> None:
    """Verifies an extractor value without a verbatim quote is dropped and reported."""
    fake = harness.fake
    fake.scripts = {
        COORDINATOR: [_update_brief("ub_1"), text("Which region should I use?")],
        EXTRACTOR: [
            _extracted(company_name=_ev("Acme Corp"), region=_ev("Asia", "operations in Asia"))
        ],
    }

    await _run(harness, text("Analyze Acme Corp", role="user"))

    [status] = function_responses(fake.requests_for(COORDINATOR)[-1], UPDATE_BRIEF_TOOL_NAME)
    assert status["dropped_unverified"] == ["region"]
    final = await _state(harness)
    assert final[sk.COMPANY_BRIEF]["region"] is None
    assert (
        harness.problems(TrajectoryExpectation(must_call=("update_brief(source=message)",))) == []
    )


@pytest.mark.asyncio
async def test_hitl_field_edits_override_captured_parameters(harness: Harness) -> None:
    """Verifies edits typed into the validation form win over the captured brief."""
    events = await _capture_and_launch(harness, "Analyze Acme Corp in US for Q1 2026")
    assert _interrupt_ids(events) == ["validate_captured_brief_1"]

    await _run(
        harness,
        hitl_response(
            "validate_captured_brief_1", cancel=False, region="Europe", time_span="FY2025"
        ),
    )

    final = await _state(harness)
    assert final[sk.COMPANY_BRIEF]["region"] == "Europe"
    assert final[sk.COMPANY_BRIEF]["time_span"] == "FY2025"
    assert final[sk.COMPANY_BRIEF]["company_name"] == "Acme Corp"
    assert final[sk.BRIEF_EVIDENCE]["region"]["source"] == "confirmation_form"
    assert final[sk.BRIEF_VERSION] == 2
    assert final[sk.IS_REPORT_CREATED] is True
    # T2: the form override is the only write outside update_brief.
    assert (
        harness.problems(TrajectoryExpectation(must_call=("update_brief(source=message)",))) == []
    )


@pytest.mark.asyncio
async def test_hitl_blank_form_submission_preserves_captured_parameters(
    harness: Harness,
) -> None:
    """Verifies submitting the validation form untouched keeps the captured parameters."""
    await _capture_and_launch(harness, "Analyze Acme Corp in US for Q1 2026")
    await _run(
        harness,
        hitl_response(
            "validate_captured_brief_1",
            cancel=False,
            company_name=None,
            time_span=None,
            region=None,
            summary=None,
        ),
    )

    final = await _state(harness)
    assert final[sk.COMPANY_BRIEF]["company_name"] == "Acme Corp"
    assert final[sk.COMPANY_BRIEF]["time_span"] == "Q1 2026"
    assert final[sk.COMPANY_BRIEF]["region"] == "US"
    assert final[sk.BRIEF_VERSION] == 1
    assert final[sk.IS_REPORT_CREATED] is True
    assert (
        harness.problems(TrajectoryExpectation(must_call=("update_brief(source=message)",))) == []
    )


@pytest.mark.asyncio
async def test_edit_then_rerun_requires_a_fresh_confirmation(harness: Harness) -> None:
    """Verifies an edit goes through brief_editor and the rerun re-asks under a new ID.

    Guards the stale-resume hazard: cycle 1's answer is still in resume_inputs, and
    must not silently approve cycle 2's parameters.
    """
    fake = harness.fake
    await _capture_and_launch(harness, "Analyze Acme Corp in US for Q1 2026")
    await _run(harness, hitl_response("validate_captured_brief_1", cancel=False))

    after_first = await _state(harness)
    assert after_first[sk.COMPANY_BRIEF]["region"] == "US"
    assert after_first[sk.VALIDATION_CYCLES] == 1

    fake.scripts[COORDINATOR] = [_update_brief("ub_2"), _run_analysis("ra_2")]
    fake.scripts[EDITOR] = [_patched(region=_ev("Asia", "region to Asia"))]
    events = await _run(harness, text("Change the region to Asia", role="user"))
    assert _interrupt_ids(events) == ["validate_captured_brief_2"]
    assert len(fake.requests_for(EDITOR)) == 1
    assert len(fake.requests_for(EXTRACTOR)) == 1

    pending = await _state(harness)
    assert pending[sk.COMPANY_BRIEF]["region"] == "Asia"
    assert pending[sk.VALIDATION_CYCLES] == 1

    await _run(harness, hitl_response("validate_captured_brief_2", cancel=False))

    final = await _state(harness)
    assert final[sk.COMPANY_BRIEF]["region"] == "Asia"
    assert final[sk.VALIDATION_CYCLES] == 2
    assert harness.problems(TrajectoryExpectation(turn=2, must_call=EDIT_AND_LAUNCH)) == []


@pytest.mark.asyncio
async def test_declining_the_form_aborts_the_run_and_allows_a_retry(harness: Harness) -> None:
    """Verifies declining the validation form blocks the analysis, then permits a retry.

    Covers the whole decline path: no searching, the user is actually told, and the retry
    opens a fresh gate instead of replaying the refusal.
    """
    fake = harness.fake
    events = await _capture_and_launch(harness, "Analyze Acme Corp in US for Q1 2026")
    assert _interrupt_ids(events) == ["validate_captured_brief_1"]

    declined = await _run(harness, hitl_response("validate_captured_brief_1", cancel=True))

    # The user must hear about it: the coordinator is not re-invoked on this path, so
    # the graph node itself has to speak.
    assert "cancelled" in _texts(declined).lower()

    after_decline = await _state(harness)
    assert after_decline.get(sk.IS_REPORT_CREATED) is not True
    assert after_decline.get(sk.REPORT_MARKDOWN) is None
    assert after_decline.get(sk.SEARCH_RESULTS) is None
    assert after_decline[sk.VALIDATION_CYCLES] == 1
    assert after_decline[sk.AWAITING_CONFIRMATION] is False

    # Retrying must open a new gate rather than rediscovering the refusal.
    fake.scripts[COORDINATOR] = [_update_brief("ub_2"), _run_analysis("ra_2")]
    fake.scripts[EDITOR] = [_patched(region=_ev("Europe"))]
    retry = await _run(harness, text("Use Europe instead", role="user"))
    assert _interrupt_ids(retry) == ["validate_captured_brief_2"]

    await _run(harness, hitl_response("validate_captured_brief_2", cancel=False))

    final = await _state(harness)
    assert final[sk.IS_REPORT_CREATED] is True
    assert final[sk.COMPANY_BRIEF]["region"] == "Europe"
    assert final[sk.VALIDATION_CYCLES] == 2
    assert (
        harness.problems(
            TrajectoryExpectation(turn=1, must_not_call=BRIEF_TOOLS),
            TrajectoryExpectation(turn=2, must_call=EDIT_AND_LAUNCH),
        )
        == []
    )


@pytest.mark.asyncio
async def test_coordinator_answers_questions_without_running_the_pipeline(
    harness: Harness,
) -> None:
    """Verifies analytical Q&A is handled by the coordinator, leaving the report untouched."""
    fake = harness.fake
    await _capture_and_launch(harness, "Analyze Acme Corp in US for Q1 2026")
    await _run(harness, hitl_response("validate_captured_brief_1", cancel=False))

    fake.scripts[COORDINATOR] = [
        text("The primary risk factors are regulatory compliance and data center capex.")
    ]
    events = await _run(harness, text("Explain the risk factors in more detail", role="user"))

    assert "regulatory compliance" in _texts(events)
    assert _interrupt_ids(events) == []

    final = await _state(harness)
    # The Q&A turn must not have started another analysis cycle or touched the brief.
    assert final[sk.VALIDATION_CYCLES] == 1
    assert final[sk.BRIEF_VERSION] == 1
    assert final[sk.REPORT_MARKDOWN] == REPORT_TEXT
    assert harness.problems(TrajectoryExpectation(turn=2, must_not_call=BRIEF_TOOLS)) == []


@pytest.mark.asyncio
async def test_intake_from_an_uploaded_document(harness: Harness) -> None:
    """Verifies an upload is stored, read by update_brief and grounded against the file."""
    fake = harness.fake
    fake.scripts = {
        COORDINATOR: [
            tool_call(UPDATE_BRIEF_TOOL_NAME, {"source": "documents"}, "ub_1"),
            text("I captured Acme Corp for FY2025 from your brief. Which region?"),
        ],
        EXTRACTOR: [
            _extracted(
                company_name=_doc_ev("Acme Corp", "Client: Acme Corp"),
                time_span=_doc_ev("FY2025", "Analysis period: FY2025"),
            )
        ],
    }

    events = await _run(harness, _upload("Here is our brief."))

    assert "Which region?" in _texts(events)
    [status] = function_responses(fake.requests_for(COORDINATOR)[-1], UPDATE_BRIEF_TOOL_NAME)
    assert status["missing_fields"] == ["region"]
    # The coordinator only ever sees the file token; the extractor reads the stored text.
    coordinator_text = request_text(fake.requests_for(COORDINATOR)[0])
    assert f"[File: {BRIEF_FILE}]" in coordinator_text
    assert "founded in 2011" not in coordinator_text
    assert "founded in 2011" in request_text(fake.requests_for(EXTRACTOR)[0])
    final = await _state(harness)
    assert final[sk.COMPANY_BRIEF]["company_name"] == "Acme Corp"
    assert final[sk.COMPANY_BRIEF]["time_span"] == "FY2025"
    assert final[sk.COMPANY_BRIEF]["region"] is None
    assert final[sk.BRIEF_EVIDENCE]["company_name"]["source"] == BRIEF_FILE
    assert [doc["extracted"] for doc in final[sk.DOCUMENTS]] == [True]
    assert (
        harness.problems(
            TrajectoryExpectation(
                turn=0,
                must_call=("update_brief(source=documents)",),
                must_not_call=("update_brief(source=message)", PIPELINE_TOOL_NAME),
            )
        )
        == []
    )


@pytest.mark.asyncio
async def test_mid_intake_document_question_is_answered_with_verified_citations(
    harness: Harness,
) -> None:
    """Verifies a question about the upload is answered from verbatim passages only.

    The document reader proposes one real passage and one invented one; only the real one
    reaches the coordinator, the brief is untouched, and nothing is launched.
    """
    fake = harness.fake
    fake.scripts = {
        COORDINATOR: [
            tool_call(UPDATE_BRIEF_TOOL_NAME, {"source": "documents"}, "ub_1"),
            text("Captured Acme Corp for FY2025. Which region?"),
            tool_call(
                SEARCH_BRIEF_DOCUMENTS,
                {"query": "When was the company founded and by whom?", "mode": "excerpts"},
                "sd_1",
            ),
            text(
                f'According to {BRIEF_FILE}: "Acme Corp was founded in 2011 by Jane Roe". '
                "Which region should the analysis cover?"
            ),
        ],
        EXTRACTOR: [
            _extracted(
                company_name=_doc_ev("Acme Corp", "Client: Acme Corp"),
                time_span=_doc_ev("FY2025", "Analysis period: FY2025"),
            )
        ],
    }
    reader = FakeGenerator(
        PassageCandidates(
            passages=[
                Passage(filename=BRIEF_FILE, quote="Acme Corp was founded in 2011 by Jane Roe"),
                Passage(filename=BRIEF_FILE, quote="Acme Corp was founded in 1987 in Lyon"),
            ]
        )
    )

    await _run(harness, _upload("Here is our brief."))
    with patch.object(document_service, "default_generator", return_value=reader):
        events = await _run(harness, text("When was the company founded and by who?", "user"))

    [result] = function_responses(fake.requests_for(COORDINATOR)[-1], SEARCH_BRIEF_DOCUMENTS)
    assert result["passages"] == [
        {"filename": BRIEF_FILE, "quote": "Acme Corp was founded in 2011 by Jane Roe"}
    ]
    assert "note" in result
    assert f'{BRIEF_FILE}: "Acme Corp was founded in 2011 by Jane Roe"' in _texts(events)
    assert BRIEF_DOCUMENT.strip().splitlines()[-1] in reader.prompts[0]
    final = await _state(harness)
    assert final[sk.BRIEF_VERSION] == 1
    assert final[sk.COMPANY_BRIEF]["region"] is None
    assert (
        harness.problems(
            TrajectoryExpectation(turn=0, must_call=("update_brief(source=documents)",)),
            TrajectoryExpectation(
                turn=1,
                must_call=("search_brief_documents(mode=excerpts)",),
                must_not_call=BRIEF_TOOLS,
            ),
        )
        == []
    )
