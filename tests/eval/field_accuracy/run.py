"""Field-accuracy evaluation of the ``update_brief`` extraction against ``labels.jsonl``.

For every labelled brief, the label document is uploaded as a text attachment to a fresh
session of a small App whose root workflow calls ``update_brief(source="documents")``. The
upload goes through ``DocumentIngestPlugin`` into an in-memory artifact service, exactly as in
the deployed app, and the real extractor runs on Vertex AI (Application Default Credentials,
configured through the usual ``.env`` / environment variables). The resulting
``state["company_brief"]`` is scored per mandatory field and a precision/recall/F1 table is
printed. The run fails (exit code 1) if any mandatory field's precision is below 1.00, since a
wrong or invented brief value is worse than a missing one, or if any label errored.

Usage:
    uv run python -m tests.eval.field_accuracy.run [--limit N] [--concurrency N] [--labels PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from google.adk import Workflow
from google.adk.agents.context import Context
from google.adk.apps import App
from google.adk.artifacts import InMemoryArtifactService
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import BaseNode
from google.genai import errors as genai_errors
from google.genai import types
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from company_health_analyst import state_keys
from company_health_analyst.plugins.document_ingest import DocumentIngestPlugin
from company_health_analyst.schemas import MANDATORY_FIELDS, MandatoryField, UpdateBriefRequest
from tests.eval.field_accuracy.scoring import (
    LABELS_PATH,
    FieldCounts,
    FlatBrief,
    LabeledBrief,
    field_outcomes,
    flatten_brief,
    format_table,
    load_labels,
    values_match,
)

logger = logging.getLogger(__name__)

APP_NAME = "field_accuracy_eval"
USER_ID = "field_accuracy_eval"
DEFAULT_CONCURRENCY = 4
MAX_ATTEMPTS = 3
RETRY_WAIT_SECONDS = 2.0
"""Base of the exponential backoff between attempts of one label."""

_TRANSIENT_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_ERROR_CODES = frozenset(
    {
        "UNAVAILABLE",
        "RESOURCE_EXHAUSTED",
        "DEADLINE_EXCEEDED",
        "INTERNAL",
        "ServerError",
        "TimeoutError",
    }
)
"""ADK error-event codes (API status, else exception class) worth retrying."""


class WorkflowError(Exception):
    """A node failure ADK reported as an error event instead of raising.

    Attributes:
        code: The event's ``error_code`` (API status such as ``UNAVAILABLE``, else the
            exception class name).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True, slots=True)
class LabelResult:
    """The extraction and score of one labelled brief.

    Attributes:
        label: The labelled example.
        predicted: The extracted mandatory field values (all None when the label errored).
        outcomes: Per-field confusion counts for this example.
        conflicts: Raw ``brief_conflicts`` the workflow recorded, if any.
        error: ``"Type: message"`` when extraction failed after all attempts.
    """

    label: LabeledBrief
    predicted: FlatBrief
    outcomes: Mapping[MandatoryField, FieldCounts]
    conflicts: list[object] = field(default_factory=list)
    error: str | None = None


def _is_transient(exc: BaseException) -> bool:
    """True for quota, timeout and server errors worth retrying."""
    if isinstance(exc, WorkflowError):
        return exc.code in _TRANSIENT_ERROR_CODES
    if isinstance(exc, genai_errors.APIError):
        return exc.code in _TRANSIENT_STATUS_CODES
    return isinstance(exc, TimeoutError)


def _default_update_brief() -> BaseNode:
    """Imports the production ``update_brief`` workflow."""
    from company_health_analyst.workflows.update_brief import update_brief_workflow

    workflow: BaseNode = update_brief_workflow
    return workflow


async def request_document_extraction(ctx: Context) -> UpdateBriefRequest:
    """Asks ``update_brief`` to read the uploaded documents, as the coordinator would.

    Args:
        ctx: The workflow context (unused; the request carries no brief values).

    Returns:
        The ``update_brief`` tool input for document extraction.
    """
    del ctx
    return UpdateBriefRequest(source="documents")


def build_runner(update_brief: BaseNode) -> Runner:
    """Builds a runner whose root workflow runs ``update_brief`` on the uploaded document.

    Args:
        update_brief: The ``update_brief`` workflow under test.

    Returns:
        A runner with in-memory session and artifact services and the document ingest plugin.
    """
    harness = Workflow(
        name="field_accuracy_harness",
        edges=[("START", request_document_extraction), (request_document_extraction, update_brief)],
    )
    app = App(name=APP_NAME, root_agent=harness, plugins=[DocumentIngestPlugin()])
    return Runner(
        app=app,
        session_service=InMemorySessionService(),
        artifact_service=InMemoryArtifactService(),
    )


def _upload(label: LabeledBrief) -> types.Content:
    """The label document as the inline text attachment the web UI would send."""
    blob = types.Blob(
        mime_type="text/markdown",
        data=label.document.encode("utf-8"),
        display_name=f"{label.id}.md",
    )
    return types.Content(role="user", parts=[types.Part(inline_data=blob)])


async def _extract_once(runner: Runner, label: LabeledBrief) -> tuple[FlatBrief, list[object]]:
    """Runs one label in a fresh session and returns the extracted brief and conflicts."""
    session_service = runner.session_service
    session = await session_service.create_session(app_name=APP_NAME, user_id=USER_ID)
    async for event in runner.run_async(
        user_id=USER_ID, session_id=session.id, new_message=_upload(label)
    ):
        if event.error_code:
            raise WorkflowError(event.error_code, event.error_message or "")
    final = await session_service.get_session(
        app_name=APP_NAME, user_id=USER_ID, session_id=session.id
    )
    state = final.state if final else {}
    conflicts = state.get(state_keys.BRIEF_CONFLICTS) or []
    return flatten_brief(state.get(state_keys.COMPANY_BRIEF)), list(conflicts)


async def _evaluate_label(
    runner: Runner, label: LabeledBrief, semaphore: asyncio.Semaphore
) -> LabelResult:
    async with semaphore:
        error: str | None = None
        predicted: FlatBrief = flatten_brief(None)
        conflicts: list[object] = []
        try:
            async for attempt in AsyncRetrying(
                retry=retry_if_exception(_is_transient),
                stop=stop_after_attempt(MAX_ATTEMPTS),
                wait=wait_exponential(multiplier=RETRY_WAIT_SECONDS),
                reraise=True,
            ):
                with attempt:
                    predicted, conflicts = await _extract_once(runner, label)
        except Exception as exc:  # A failed label is scored as empty and reported.
            error = str(exc) if isinstance(exc, WorkflowError) else f"{type(exc).__name__}: {exc}"
            logger.warning("Label %s failed: %s", label.id, error)
    return LabelResult(
        label=label,
        predicted=predicted,
        outcomes=field_outcomes(predicted, label.expected),
        conflicts=conflicts,
        error=error,
    )


async def evaluate_labels(
    labels: Sequence[LabeledBrief],
    *,
    update_brief: BaseNode | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
) -> list[LabelResult]:
    """Extracts and scores every label with at most ``concurrency`` sessions in flight.

    Args:
        labels: The labelled briefs.
        update_brief: Workflow under test; defaults to the production ``update_brief``.
        concurrency: Maximum number of labels processed at once.

    Returns:
        One result per label, in input order.
    """
    runner = build_runner(update_brief or _default_update_brief())
    semaphore = asyncio.Semaphore(concurrency)
    return list(
        await asyncio.gather(*(_evaluate_label(runner, label, semaphore) for label in labels))
    )


def aggregate(results: Sequence[LabelResult]) -> dict[MandatoryField, FieldCounts]:
    """Sums the per-field outcomes of all results."""
    totals: dict[MandatoryField, FieldCounts] = {name: FieldCounts() for name in MANDATORY_FIELDS}
    for result in results:
        for name, counts in result.outcomes.items():
            totals[name] = totals[name] + counts
    return totals


def precision_failures(scores: Mapping[MandatoryField, FieldCounts]) -> list[str]:
    """Describes every mandatory field whose precision is below 1.00."""
    return [
        f"{name} precision {scores[name].precision:.2f} < 1.00"
        for name in MANDATORY_FIELDS
        if scores[name].precision < 1.0
    ]


def render_report(results: Sequence[LabelResult]) -> str:
    """Renders the score table, per-label mismatches and the pass/fail verdict."""
    scores = aggregate(results)
    lines = [f"# Field accuracy: update_brief ({len(results)} labels)", "", format_table(scores)]
    mismatches: list[str] = []
    for result in results:
        if result.error:
            mismatches.append(f"- {result.label.id}: ERROR {result.error}")
            continue
        for name in MANDATORY_FIELDS:
            expected = result.label.expected[name]
            got = result.predicted[name]
            if (got is None and not expected) or values_match(got, expected):
                continue
            mismatches.append(f"- {result.label.id}: {name} expected {expected!r}, got {got!r}")
    if mismatches:
        lines += ["", "## Mismatches", *mismatches]
    failures = precision_failures(scores)
    errored = sum(result.error is not None for result in results)
    if errored:
        failures.append(f"{errored} label(s) errored")
    verdict = "PASS" if not failures else f"FAIL: {'; '.join(failures)}"
    lines += ["", verdict]
    return "\n".join(lines) + "\n"


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}") from exc
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value}")
    return number


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m tests.eval.field_accuracy.run",
        description="Score update_brief extraction against labelled synthetic briefs.",
    )
    parser.add_argument("--labels", type=Path, default=LABELS_PATH, help="labels JSONL file")
    parser.add_argument("--limit", type=_positive_int, help="only evaluate the first N labels")
    parser.add_argument(
        "--concurrency",
        type=_positive_int,
        default=DEFAULT_CONCURRENCY,
        help=f"labels evaluated in parallel ({DEFAULT_CONCURRENCY})",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, *, update_brief: BaseNode | None = None) -> int:
    """Runs the evaluation and prints the report.

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``).
        update_brief: Workflow under test; defaults to the production ``update_brief``.

    Returns:
        0 when every mandatory precision is 1.00 and no label errored, else 1.
    """
    args = _parse_args(argv)
    labels = load_labels(args.labels)[: args.limit]
    results = asyncio.run(
        evaluate_labels(labels, update_brief=update_brief, concurrency=args.concurrency)
    )
    report = render_report(results)
    sys.stdout.write(report)
    return 0 if report.rstrip().endswith("PASS") else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    sys.exit(main())
