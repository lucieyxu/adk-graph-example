"""Offline tests of the hardened V2 session benchmark's trajectory recording and checks.

Gemini is replaced by a scripted fake at the google-genai SDK boundary. The app under test is
a minimal coordinator with stub tools named like the V2 tools, so the benchmark plumbing
(artifact-backed uploads, per-turn event recording, T1-T4 checks) is exercised end to end.
"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.genai import models as genai_models
from google.genai import types

from benchmarks.instrumentation import ADK_AGENT_LABEL, BenchmarkInstrumentation
from benchmarks.results import RunResult
from benchmarks.v2_hardened_benchmark import (
    TRAJECTORY_CHECK,
    V2_SCENARIO,
    HardenedSessionBenchmark,
)
from benchmarks.workflow_as_tool_benchmark import SCENARIO, Step
from company_health_analyst.plugins.document_ingest import DocumentIngestPlugin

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
