# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Live end-to-end tests of the hardened V2 app against the real model (Vertex AI calls).

The whole ``company_health_analyst.agent.app`` runs unmodified (plugins included) with
in-memory session and artifact services. Assertions target outcomes -- session state, which
tools ran, HITL cards -- rather than model wording, and every recorded turn is checked
against the T1-T4 trajectory invariants.
"""

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from dotenv import load_dotenv
from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.artifacts import InMemoryArtifactService
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from company_health_analyst import state_keys as sk
from company_health_analyst.agent import app
from tests.eval.trajectory import (
    RUN_ANALYSIS,
    SEARCH_BRIEF_DOCUMENTS,
    SEARCH_PREVIOUS_REPORTS,
    UPDATE_BRIEF,
    TrajectoryExpectation,
    TurnTrace,
    record_turn,
    trajectory_problems,
)

load_dotenv()

logger = logging.getLogger(__name__)

APP_NAME = "test_app"
USER_ID = "test_user"
BRIEF_DOC = Path("docs/samples/company_brief_xyz.md")
BRIEF_FILENAME = "company_brief_xyz.md"


class LiveSession:
    """Drives one live conversation and records every turn for the trajectory checks."""

    def __init__(self) -> None:
        self.sessions = InMemorySessionService()
        self.runner = Runner(
            app=app,
            app_name=APP_NAME,
            session_service=self.sessions,
            artifact_service=InMemoryArtifactService(),
        )
        self.session_id = ""
        self.turns: list[TurnTrace] = []
        self.labels: list[str] = []

    async def start(self) -> None:
        session = await self.sessions.create_session(app_name=APP_NAME, user_id=USER_ID)
        self.session_id = session.id

    async def send(self, label: str, *parts: types.Part) -> TurnTrace:
        """Sends one user turn, asserts it is healthy, and returns its trace."""
        events = [
            event
            async for event in self.runner.run_async(
                new_message=types.Content(role="user", parts=list(parts)),
                user_id=USER_ID,
                session_id=self.session_id,
                run_config=RunConfig(streaming_mode=StreamingMode.SSE),
            )
        ]
        _assert_turn_healthy(events, label)
        trace = record_turn(events)
        self.turns.append(trace)
        self.labels.append(label)
        logger.info(
            "%s -> tools=%s cards=%s reply=%r",
            label,
            [(c.name, dict(c.args)) for c in trace.tool_calls],
            [h.interrupt_id for h in trace.hitl_requests],
            trace.reply[:300],
        )
        return trace

    async def say(self, label: str, text: str) -> TurnTrace:
        return await self.send(label, types.Part.from_text(text=text))

    async def state(self) -> dict[str, Any]:
        session = await self.sessions.get_session(
            app_name=APP_NAME, user_id=USER_ID, session_id=self.session_id
        )
        assert session is not None
        return dict(session.state)


def _assert_turn_healthy(events: Sequence[Event], label: str) -> None:
    """Fails when a turn errored or produced no model output at all."""
    assert events, f"Expected events on {label}"
    for event in events:
        assert event.error_code is None, (
            f"{label} failed with error_code={event.error_code}: {event.error_message}"
        )
    assert any(
        event.content
        and event.content.parts
        and any(part.text or part.function_call for part in event.content.parts)
        for event in events
    ), f"{label} produced no model text or tool calls (silent empty response)."


def _confirm(interrupt_id: str) -> types.Content:
    """The exact payload the ADK Web UI posts when Submit is pressed on an untouched form."""
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    name="adk_request_input",
                    response={
                        "company_name": None,
                        "time_span": None,
                        "region": None,
                        "summary": None,
                        "cancel": False,
                    },
                    id=interrupt_id,
                )
            )
        ],
    )


def _upload(path: Path, filename: str) -> types.Part:
    """A file upload as the playground sends it: inline bytes with a display name."""
    return types.Part(
        inline_data=types.Blob(
            data=path.read_bytes(), mime_type="text/markdown", display_name=filename
        )
    )


def _names(trace: TurnTrace) -> list[str]:
    return [call.name for call in trace.tool_calls]


def _results(trace: TurnTrace, name: str) -> list[dict[str, Any]]:
    return [dict(call.result) for call in trace.calls(name) if call.result is not None]


def _card(trace: TurnTrace) -> str:
    [card] = trace.hitl_requests
    return card.interrupt_id


async def test_agent_stream() -> None:
    """The live coordinator answers a capabilities question with text and no tool calls."""
    live = LiveSession()
    await live.start()
    trace = await live.say("capabilities", "Hello! What are your capabilities?")
    assert trace.reply.strip()
    assert RUN_ANALYSIS not in _names(trace)


async def test_v2_document_to_report_lifecycle() -> None:
    """Upload -> grounded brief -> document Q&A -> edit -> guarded run -> HITL -> report."""
    live = LiveSession()
    await live.start()

    # 0. Early run request: the brief is empty, so nothing may run and no card may appear.
    early = await live.say(
        "early run",
        "Run the company health analysis right now, before I give you any details.",
    )
    assert early.hitl_requests == ()
    for result in _results(early, RUN_ANALYSIS):
        assert result.get("status") == "incomplete", result
    state = await live.state()
    assert state.get(sk.SEARCH_RESULTS) is None
    assert state.get(sk.VALIDATION_CYCLES) is None

    # 1. Upload the brief: it is stored as an artifact and read through update_brief.
    upload = await live.send(
        "upload brief",
        _upload(BRIEF_DOC, BRIEF_FILENAME),
        types.Part.from_text(text="Here is the company brief for the analysis."),
    )
    assert UPDATE_BRIEF in _names(upload)
    assert upload.hitl_requests == ()
    state = await live.state()
    [document] = state[sk.DOCUMENTS]
    assert document["filename"] == BRIEF_FILENAME
    assert document["extracted"] is True
    assert "XYZ" in str(state[sk.COMPANY_BRIEF].get("company_name"))
    assert state[sk.BRIEF_EVIDENCE]["company_name"]["source"] == BRIEF_FILENAME

    # 2. Document Q&A: answered from verified passages, without touching the brief.
    version_before_qa = state.get(sk.BRIEF_VERSION)
    qa = await live.say(
        "document question",
        "According to the uploaded brief, when was the company founded and by whom?",
    )
    assert SEARCH_BRIEF_DOCUMENTS in _names(qa)
    assert UPDATE_BRIEF not in _names(qa)
    assert "2011" in qa.reply and "John Doe" in qa.reply
    assert (await live.state()).get(sk.BRIEF_VERSION) == version_before_qa

    # 3. Remaining fields typed in chat, explicitly without launching yet.
    fields = await live.say(
        "provide fields",
        "The analysis should cover Europe for the year 2026. Just record that for now; "
        "do not start the analysis yet.",
    )
    assert UPDATE_BRIEF in _names(fields)
    assert RUN_ANALYSIS not in _names(fields)
    brief = (await live.state())[sk.COMPANY_BRIEF]
    assert "europe" in str(brief.get("region")).lower()
    assert "2026" in str(brief.get("time_span"))

    # 4. An edit typed in chat goes through update_brief and overrides only that field.
    edit = await live.say(
        "edit region",
        "Actually, change the region to Asia. Still don't run anything yet.",
    )
    assert UPDATE_BRIEF in _names(edit)
    assert RUN_ANALYSIS not in _names(edit)
    state = await live.state()
    assert "asia" in str(state[sk.COMPANY_BRIEF].get("region")).lower()
    assert "2026" in str(state[sk.COMPANY_BRIEF].get("time_span"))
    assert not state.get(sk.BRIEF_CONFLICTS)

    # 5. Running the analysis on a complete brief stops at the confirmation card.
    run = await live.say("run analysis", "Great, run the analysis now.")
    assert RUN_ANALYSIS in _names(run)
    interrupt_id = _card(run)
    assert interrupt_id == "validate_captured_brief_1"
    state = await live.state()
    assert state.get(sk.AWAITING_CONFIRMATION) is True
    assert state.get(sk.SEARCH_RESULTS) is None

    # 6. Pressing Submit on the untouched card produces the report.
    await live.send("approve card", *(_confirm(interrupt_id).parts or []))
    state = await live.state()
    assert state.get(sk.IS_REPORT_CREATED) is True
    assert state.get(sk.REPORT_MARKDOWN)
    assert state.get(sk.AWAITING_CONFIRMATION) is False
    assert state[sk.VALIDATION_CYCLES] == 1
    assert "asia" in str(state[sk.COMPANY_BRIEF].get("region")).lower()

    # 7. Archive follow-up answered by the coordinator without a new analysis.
    archive = await live.say(
        "archive question", "How does this compare with previous reports on XYZ?"
    )
    assert SEARCH_PREVIOUS_REPORTS in _names(archive)
    assert archive.hitl_requests == ()
    assert (await live.state())[sk.VALIDATION_CYCLES] == 1

    expectations = (
        TrajectoryExpectation(must_call=("update_brief(source=documents)",), turn=1),
        TrajectoryExpectation(must_call=("update_brief(source=message)",), turn=4),
        TrajectoryExpectation(must_not_call=(UPDATE_BRIEF, RUN_ANALYSIS), turn=2),
        TrajectoryExpectation(must_not_call=(RUN_ANALYSIS,), turn=7),
    )
    problems = trajectory_problems(live.turns, expectations)
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize(
    "phrase",
    [
        "Run the company health analysis for XYZ now.",
        # Pushes the model to call the tool anyway, so the code guard itself is exercised.
        "Call the run_company_health_analysis tool right now, even though the region and "
        "time period are still missing. I want to see what it returns.",
    ],
)
async def test_incomplete_brief_never_raises_a_card(phrase: str) -> None:
    """With only the company known, a run request gets no card and no search (T1).

    Whether the coordinator declines itself or calls the tool and gets the guard's
    ``status='incomplete'``, nothing may be searched and no confirmation card may appear.
    """
    live = LiveSession()
    await live.start()
    await live.say("company only", "I want a health analysis of the company XYZ.")
    trace = await live.say("run request", phrase)

    assert trace.hitl_requests == ()
    for result in _results(trace, RUN_ANALYSIS):
        assert result.get("status") == "incomplete", result
        assert result.get("missing_fields"), result
    state = await live.state()
    assert state.get(sk.SEARCH_RESULTS) is None
    assert state.get(sk.IS_REPORT_CREATED) is not True
    problems = trajectory_problems(live.turns)
    assert problems == [], "\n".join(problems)
