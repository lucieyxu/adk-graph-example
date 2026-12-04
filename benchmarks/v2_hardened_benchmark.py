"""Multi-turn latency, token and trajectory benchmark for the hardened V2 company_health_analyst.

Replays the same six-step conversation as :mod:`benchmarks.workflow_as_tool_benchmark` so the
hardened V2 app can be compared directly with the preserved topology baselines, but with the
checks of the V2 flow: the uploaded brief is stored through ``DocumentIngestPlugin`` (an
in-memory artifact service is wired in) and handed to ``update_brief``, the founder question is
answered from ``search_brief_documents``, the analysis is launched and approved through its HITL
card, and the region edit goes through ``update_brief`` before the rerun.

On top of the per-step checks, every turn's raw ADK events are recorded and the whole session
is checked against the T1-T4 trajectory invariants of :mod:`tests.eval.trajectory`. Each
violation is reported as its own failed check, so the report shows exactly what went wrong.

Usage:
    uv run python -m benchmarks.v2_hardened_benchmark --runs 10
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import logging
import platform
import sys
from collections import defaultdict
from collections.abc import AsyncGenerator, Sequence
from contextlib import aclosing
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Any

from google.adk.agents.run_config import RunConfig, StreamingMode
from google.adk.apps import App
from google.adk.artifacts import InMemoryArtifactService
from google.adk.events import Event
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService
from google.genai import types

from benchmarks.instrumentation import BenchmarkInstrumentation
from benchmarks.report import render_markdown, summarize
from benchmarks.results import RunResult
from benchmarks.workflow_as_tool_benchmark import (
    SCENARIO,
    THINKING_LEVELS,
    WATCHED_NODES,
    SessionBenchmark,
    Step,
    _parse_args,
    load_attachment,
)
from company_health_analyst.agent import app as agent_app
from company_health_analyst.app_utils.config import AGENT_MODEL, GCP_LOCATION, GCP_PROJECT_ID
from tests.eval.trajectory import (
    COORDINATOR,
    TrajectoryExpectation,
    record_turn,
    trajectory_problems,
)

logger = logging.getLogger("benchmarks.v2_hardened_benchmark")

RESULTS_PREFIX = "v2_hardened_benchmark"
TRAJECTORY_CHECK = "trajectory: T1-T4 invariants and expectations hold"

_V2_TOOLS: dict[str, str] = {
    "2 submit company brief (.md)": "update_brief",
    "3 founder question": "search_brief_documents",
    "5 compare with previous reports": "search_previous_reports",
}

V2_SCENARIO: tuple[Step, ...] = tuple(
    replace(step, expected_tool=_V2_TOOLS.get(step.label, step.expected_tool)) for step in SCENARIO
)
"""The baseline conversation with the tool each step must use in the V2 flow."""

V2_EXPECTATIONS: tuple[TrajectoryExpectation, ...] = (
    TrajectoryExpectation(
        must_call=("update_brief(source=documents)", "update_brief(source=message)"),
    ),
)
"""Session-level expectations: the upload and the typed edits both go through update_brief."""


class _RecordingRunner(Runner):
    """A Runner that keeps the raw events of every ``run_async`` call, per session."""

    def __init__(
        self,
        *,
        app: App,
        session_service: BaseSessionService,
        artifact_service: InMemoryArtifactService,
    ) -> None:
        super().__init__(
            app=app, session_service=session_service, artifact_service=artifact_service
        )
        self.turns: defaultdict[str, list[list[Event]]] = defaultdict(list)

    async def run_async(
        self,
        *,
        user_id: str,
        session_id: str,
        invocation_id: str | None = None,
        new_message: types.Content | None = None,
        state_delta: dict[str, Any] | None = None,
        run_config: RunConfig | None = None,
        yield_user_message: bool = False,
        abort_signal: asyncio.Event | None = None,
    ) -> AsyncGenerator[Event, None]:
        """Runs one turn like ``Runner.run_async`` and records its events."""
        events: list[Event] = []
        self.turns[session_id].append(events)
        stream = super().run_async(
            user_id=user_id,
            session_id=session_id,
            invocation_id=invocation_id,
            new_message=new_message,
            state_delta=state_delta,
            run_config=run_config,
            yield_user_message=yield_user_message,
            abort_signal=abort_signal,
        )
        async with aclosing(stream) as agent_events:
            async for event in agent_events:
                events.append(event)
                yield event


class HardenedSessionBenchmark(SessionBenchmark):
    """Session benchmark for the V2 app that also checks the T1-T4 trajectory invariants."""

    def __init__(
        self,
        app: App,
        *,
        attachment: types.Part,
        scenario: Sequence[Step] = V2_SCENARIO,
        expectations: Sequence[TrajectoryExpectation] = V2_EXPECTATIONS,
        streaming: StreamingMode = StreamingMode.SSE,
        max_nudges: int = 2,
        turn_timeout_s: float = 300.0,
    ) -> None:
        """Initializes the benchmark.

        Args:
            app: The ADK app under test; its root agent must be the V2 coordinator.
            attachment: The document attached by steps with ``attach_doc``.
            scenario: The scripted steps replayed in every run.
            expectations: Session-level ``must_call`` / ``must_not_call`` expectations.
            streaming: ADK streaming mode used for every turn.
            max_nudges: Follow-ups allowed when a step does not launch the expected report.
            turn_timeout_s: Seconds before a turn is abandoned and its run fails.
        """
        super().__init__(
            app,
            attachment=attachment,
            scenario=scenario,
            streaming=streaming,
            max_nudges=max_nudges,
            turn_timeout_s=turn_timeout_s,
        )
        if app.root_agent is None or app.root_agent.name != COORDINATOR:
            logger.warning("Root agent is not %s; trajectory checks may not apply.", COORDINATOR)
        self._expectations = tuple(expectations)
        # Replaces the base runner: uploads need an artifact service for DocumentIngestPlugin,
        # and the raw events of every turn are needed for the trajectory checks.
        self._recorder = _RecordingRunner(
            app=app, session_service=self._sessions, artifact_service=InMemoryArtifactService()
        )
        self._runner = self._recorder

    async def run_session(self, index: int, *, warmup: bool = False) -> RunResult:
        """Replays the scenario in a new session, then checks its trajectory.

        Args:
            index: 1-based run number used in logs and results.
            warmup: Whether the run is excluded from statistics.

        Returns:
            The run, with a trajectory check plus one failed check per violation.
        """
        run = await super().run_session(index, warmup=warmup)
        turns = [record_turn(events) for events in self._recorder.turns.pop(run.session_id, [])]
        problems = trajectory_problems(turns, self._expectations)
        run.checks[TRAJECTORY_CHECK] = not problems
        for problem in problems:
            run.checks[f"trajectory: {problem}"] = False
            logger.warning("run %d trajectory problem: %s", index, problem)
        return run


async def _benchmark(
    runs: int,
    *,
    attachment: types.Part,
    streaming: StreamingMode,
    max_nudges: int,
    turn_timeout_s: float,
    warmup: int,
    concurrency: int,
) -> tuple[list[RunResult], int]:
    """Runs the benchmark under instrumentation.

    Returns:
        All runs, and the number of Gemini requests observed outside any run.
    """
    with BenchmarkInstrumentation() as instrumentation:
        benchmark = HardenedSessionBenchmark(
            agent_app,
            attachment=attachment,
            streaming=streaming,
            max_nudges=max_nudges,
            turn_timeout_s=turn_timeout_s,
        )
        results = await benchmark.run(runs=runs, warmup=warmup, concurrency=concurrency)
        return results, instrumentation.unattributed_calls


def main(argv: Sequence[str] | None = None) -> int:
    """Runs the benchmark, prints the Markdown report and writes JSON and Markdown results.

    Args:
        argv: Command-line arguments (same options as the workflow-as-tool benchmark).

    Returns:
        0 when every measured run completed, 1 otherwise.
    """
    args = _parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("benchmarks").setLevel(args.log_level)

    attachment = load_attachment(args.doc)
    started = datetime.now(UTC)
    runs, unattributed = asyncio.run(
        _benchmark(
            args.runs,
            attachment=attachment,
            streaming=StreamingMode.SSE if args.streaming == "sse" else StreamingMode.NONE,
            max_nudges=args.max_nudges,
            turn_timeout_s=args.turn_timeout,
            warmup=args.warmup,
            concurrency=args.concurrency,
        )
    )
    summary = summarize(runs, unattributed_requests=unattributed, watched_nodes=WATCHED_NODES)
    root = agent_app.root_agent.name if agent_app.root_agent else ""
    metadata: dict[str, Any] = {
        "agent": "company_health_analyst",
        "topology": "v2_hardened",
        "root_agent": root,
        "model": AGENT_MODEL,
        "thinking_levels": THINKING_LEVELS,
        "streaming": args.streaming,
        "runs": args.runs,
        "warmup": args.warmup,
        "concurrency": args.concurrency,
        "max_nudges": args.max_nudges,
        "doc": str(args.doc),
        "project": GCP_PROJECT_ID,
        "location": GCP_LOCATION,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "google_adk": importlib.metadata.version("google-adk"),
        "google_genai": importlib.metadata.version("google-genai"),
        "python": platform.python_version(),
    }
    report = render_markdown(
        "Session benchmark: company_health_analyst (hardened V2)",
        {
            "Topology": f"`{root}` LlmAgent with `update_brief`, `search_brief_documents` and "
            "the guarded `run_company_health_analysis` workflow tools",
            "Model": f"`{AGENT_MODEL}`, thinking levels "
            + ", ".join(f"{agent} `{level}`" for agent, level in THINKING_LEVELS.items()),
            "Runs": f"{summary.measured_runs} measured ({summary.ok_runs} completed), "
            f"{args.warmup} warm-up, concurrency {args.concurrency}",
            "Scenario": f"{len(V2_SCENARIO)} scripted steps, HITL forms submitted as the ADK Web "
            "UI does, T1-T4 trajectory invariants checked per session, "
            f"streaming `{args.streaming}`",
            "Project / location": f"`{GCP_PROJECT_ID}` / `{GCP_LOCATION}`",
            "Started (UTC)": started.strftime("%Y-%m-%d %H:%M:%S"),
            "Versions": f"google-adk {metadata['google_adk']}, "
            f"google-genai {metadata['google_genai']}, Python {metadata['python']}",
        },
        summary,
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stem = args.output_dir / f"{RESULTS_PREFIX}_{started.strftime('%Y%m%dT%H%M%SZ')}"
    payload = {
        "metadata": metadata,
        "summary": asdict(summary),
        "runs": [
            {**asdict(run), "ok": run.ok, "e2e_s": run.e2e_s, "tokens": asdict(run.tokens)}
            for run in runs
        ],
    }
    stem.with_suffix(".json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    stem.with_suffix(".md").write_text(report, encoding="utf-8")
    logger.info("Results written to %s.json and %s.md", stem, stem)
    sys.stdout.write(report + "\n")
    return 0 if summary.ok_runs == summary.measured_runs else 1


if __name__ == "__main__":
    raise SystemExit(main())
