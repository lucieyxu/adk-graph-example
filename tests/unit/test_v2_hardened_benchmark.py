"""Offline tests of the hardened V2 session benchmark's trajectory recording and checks.

Gemini is replaced by a scripted fake at the google-genai SDK boundary. The app under test is
a minimal coordinator with stub tools named like the V2 tools, so the benchmark plumbing
(artifact-backed uploads, per-turn event recording, T1-T4 checks) is exercised end to end.
"""

import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.genai import models as genai_models
from google.genai import types

from benchmarks.instrumentation import ADK_AGENT_LABEL, BenchmarkInstrumentation
from benchmarks.results import RunResult
from benchmarks.v2_hardened_benchmark import (
    RESULTS_PREFIX,
    TRAJECTORY_CHECK,
    V2_SCENARIO,
    HardenedSessionBenchmark,
    main,
)
from benchmarks.workflow_as_tool_benchmark import (
    DEFAULT_DOC,
    SCENARIO,
    THINKING_LEVELS,
    Step,
    load_attachment,
)
from company_health_analyst.agent import app
from company_health_analyst.plugins.document_ingest import DocumentIngestPlugin
from company_health_analyst.services import document_service
from company_health_analyst.services.document_service import Passage, PassageCandidates
from tests.eval.trajectory import SEARCH_BRIEF_DOCUMENTS
from tests.unit.test_search_brief_documents import FakeGenerator
from tests.unit.test_workflow_as_tool_benchmark import (
    ScriptedGemini,
    _latest_function_response,
    _latest_user_text,
)
from tests.unit.test_workflow_as_tool_benchmark import _reply as scripted_reply

COORDINATOR = "company_health_coordinator"
UPLOAD = types.Part(
    inline_data=types.Blob(
        mime_type="text/markdown", data=b"# Company brief: XYZ", display_name="brief.md"
    )
)
MINI_SCENARIO = (
    Step("1 upload", attach_doc=True, expected_tool="update_brief"),
    Step("2 founder", text="When was it founded?", expected_tool="search_brief_documents"),
    Step(
        "3 compare", text="Compare with previous reports", expected_tool="search_previous_reports"
    ),
)


async def update_brief(source: str) -> dict[str, Any]:
    """Stub of the update_brief workflow tool."""
    return {"stage": "collecting", "source": source}


async def search_brief_documents(query: str) -> dict[str, Any]:
    """Stub of the document search tool."""
    return {"passages": [{"quote": "Founded in 2011", "query": query}]}


async def search_previous_reports(query: str) -> dict[str, Any]:
    """Stub of the report archive search tool."""
    return {"reports": [query]}


def _app() -> App:
    coordinator = LlmAgent(
        name=COORDINATOR,
        model="gemini-3.8-flash",
        instruction="Help with company briefs.",
        tools=[update_brief, search_brief_documents, search_previous_reports],
    )
    return App(name="mini_v2", root_agent=coordinator, plugins=[DocumentIngestPlugin()])


class ScriptedCoordinator:
    """Answers like the V2 coordinator; ``double_update`` violates T3 on upload."""

    def __init__(self, *, double_update: bool = False) -> None:
        self.double_update = double_update

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def generate_content_stream(_: genai_models.AsyncModels, **kwargs: Any) -> Any:
            response = self.respond(kwargs["contents"], kwargs.get("config"))

            async def chunks() -> AsyncIterator[types.GenerateContentResponse]:
                yield response

            return chunks()

        async def generate_content(_: genai_models.AsyncModels, **kwargs: Any) -> Any:
            return self.respond(kwargs["contents"], kwargs.get("config"))

        monkeypatch.setattr(genai_models.AsyncModels, "generate_content", generate_content)
        monkeypatch.setattr(
            genai_models.AsyncModels, "generate_content_stream", generate_content_stream
        )

    def respond(self, contents: Any, config: Any) -> types.GenerateContentResponse:
        assert (getattr(config, "labels", None) or {})[ADK_AGENT_LABEL] == COORDINATOR
        parts = contents[-1].parts or []
        if any(part.function_response for part in parts):
            return _reply([types.Part(text="Done.")])
        text = " ".join(part.text for part in parts if part.text).lower()
        if "[file:" in text:
            calls = [_call("update_brief", source="documents", call_id="u1")]
            if self.double_update:
                calls.append(_call("update_brief", source="message", call_id="u2"))
            return _reply(calls)
        if "founded" in text:
            return _reply([_call("search_brief_documents", query="founder")])
        if "compare" in text:
            return _reply([_call("search_previous_reports", query="XYZ")])
        return _reply([types.Part(text="Hello.")])


def _call(name: str, call_id: str = "", **args: Any) -> types.Part:
    return types.Part(function_call=types.FunctionCall(name=name, args=args, id=call_id or None))


def _reply(parts: list[types.Part]) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=parts),
                finish_reason=types.FinishReason.STOP,
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=10, candidates_token_count=5, total_token_count=15
        ),
    )


async def _run(coordinator: ScriptedCoordinator, monkeypatch: pytest.MonkeyPatch) -> RunResult:
    coordinator.install(monkeypatch)
    with BenchmarkInstrumentation():
        benchmark = HardenedSessionBenchmark(
            _app(), attachment=UPLOAD, scenario=MINI_SCENARIO, expectations=()
        )
        (run,) = await benchmark.run(runs=1)
    return run


async def test_clean_trajectory_passes_every_check(monkeypatch: pytest.MonkeyPatch) -> None:
    run = await _run(ScriptedCoordinator(), monkeypatch)

    assert run.ok, run.error
    assert run.checks[TRAJECTORY_CHECK] is True
    assert all(run.checks.values()), run.checks
    # The upload reached the coordinator as a [File: ...] token, so it was stored as an artifact.
    assert run.checks["1 upload: calls update_brief"]


async def test_trajectory_violations_fail_the_run_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    run = await _run(ScriptedCoordinator(double_update=True), monkeypatch)

    assert run.checks[TRAJECTORY_CHECK] is False
    failing = [name for name, ok in run.checks.items() if not ok]
    assert any(name.startswith("trajectory: turn 0: T3") for name in failing), failing


def test_v2_scenario_replays_the_same_conversation_with_v2_tool_checks() -> None:
    assert [step.text for step in V2_SCENARIO] == [step.text for step in SCENARIO]
    assert [step.attach_doc for step in V2_SCENARIO] == [step.attach_doc for step in SCENARIO]
    tools = {step.label: step.expected_tool for step in V2_SCENARIO if step.expected_tool}
    assert tools == {
        "2 submit company brief (.md)": "update_brief",
        "3 founder question": "search_brief_documents",
        "5 compare with previous reports": "search_previous_reports",
    }


# --------------------------------------------------------------------------- real V2 app


class DocumentAwareGemini(ScriptedGemini):
    """The V2 scripted coordinator, answering the founder question from the uploaded brief."""

    def _coordinate(self, contents: list[types.Content]) -> types.GenerateContentResponse:
        result = _latest_function_response(contents)
        if result is not None and result.name == SEARCH_BRIEF_DOCUMENTS:
            passages = dict(result.response or {}).get("passages") or []
            quote = passages[0]["quote"] if passages else "not stated"
            return scripted_reply(COORDINATOR, text=f'The brief says: "{quote}" (2011, John Doe).')
        if result is None and "founded" in _latest_user_text(contents):
            call = types.FunctionCall(
                name=SEARCH_BRIEF_DOCUMENTS,
                args={"query": "When was the company founded and by whom?", "mode": "excerpts"},
            )
            return scripted_reply(COORDINATOR, call=call)
        return super()._coordinate(contents)


FOUNDER_QUOTE = "XYZ was founded in late 2011 by John Doe"


@pytest.fixture
def document_reader() -> Iterator[FakeGenerator]:
    """Scripts the document reader with one verified founder passage per run."""
    reader = FakeGenerator(
        *[PassageCandidates(passages=[Passage(filename="", quote=FOUNDER_QUOTE)])] * 4
    )
    with patch.object(document_service, "default_generator", return_value=reader):
        yield reader


async def test_v2_app_session_passes_every_step_and_trajectory_check(
    monkeypatch: pytest.MonkeyPatch, document_reader: FakeGenerator
) -> None:
    DocumentAwareGemini().install(monkeypatch)
    _cite_uploaded_file(monkeypatch)

    with BenchmarkInstrumentation() as instrumentation:
        benchmark = HardenedSessionBenchmark(app, attachment=load_attachment(DEFAULT_DOC))
        (run,) = await benchmark.run(runs=1)

    assert instrumentation.unattributed_calls == 0
    assert run.ok, run.error
    assert all(run.checks.values()), {k: v for k, v in run.checks.items() if not v}
    assert run.checks[TRAJECTORY_CHECK] is True
    assert run.checks["3 founder question: calls search_brief_documents"] is True
    assert run.final_brief["region"] == "Asia"
    assert [turn.label for turn in run.turns][-2:] == [
        "6 change region to asia",
        "6 change region to asia › HITL approve",
    ]
    assert document_reader.prompts, "search_brief_documents never reached the document reader"


def test_main_records_v2_metadata_and_thinking_levels(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    document_reader: FakeGenerator,
    capsys: pytest.CaptureFixture[str],
) -> None:
    DocumentAwareGemini().install(monkeypatch)
    _cite_uploaded_file(monkeypatch)

    exit_code = main(["--runs", "1", "--output-dir", str(tmp_path)])

    assert exit_code == 0
    (results,) = tmp_path.glob(f"{RESULTS_PREFIX}_*.json")
    payload = json.loads(results.read_text(encoding="utf-8"))
    assert payload["metadata"]["topology"] == "v2_hardened"
    assert payload["metadata"]["thinking_levels"] == THINKING_LEVELS
    assert payload["runs"][0]["checks"][TRAJECTORY_CHECK] is True
    out = capsys.readouterr().out
    assert "# Session benchmark: company_health_analyst (hardened V2)" in out
    assert "thinking levels" in out


def _cite_uploaded_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """Points the scripted founder passage at whatever filename the upload was stored under."""
    original = document_service.quote_passages

    async def quote_passages(query: str, documents: dict[str, str], **kwargs: Any) -> Any:
        reader = document_service.default_generator()
        assert isinstance(reader, FakeGenerator)
        (filename,) = documents
        for response in reader.responses:
            assert isinstance(response, PassageCandidates)
            for passage in response.passages:
                passage.filename = filename
        return await original(query, documents, **kwargs)

    monkeypatch.setattr(document_service, "quote_passages", quote_passages)
