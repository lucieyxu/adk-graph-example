"""Offline tests for the field-accuracy CLI orchestration (fake update_brief, no Vertex)."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from google.adk import Workflow
from google.adk.agents.context import Context
from google.genai import errors as genai_errors

from company_health_analyst.schemas import UpdateBriefRequest
from company_health_analyst.services.document_service import list_documents, load_document_text
from tests.eval.field_accuracy import run as fa_run
from tests.eval.field_accuracy.scoring import FieldCounts, LabeledBrief

LABELS = [
    LabeledBrief(
        id="clean-01",
        document="Company: Acme Corp. Period: FY2025. Region: Europe.",
        expected={"company_name": "Acme Corp", "time_span": "FY2025", "region": "Europe"},
    ),
    LabeledBrief(
        id="missing-02",
        document="Northwind Traders health check for Q2 2026.",
        expected={"company_name": "Northwind Traders", "time_span": "Q2 2026", "region": None},
    ),
]

PREDICTIONS: dict[str, dict[str, Any]] = {
    LABELS[0].document: {"company_name": "Acme Corp", "time_span": "FY2025", "region": "Europe"},
    LABELS[1].document: {"company_name": "Northwind Traders", "time_span": "Q2 2026"},
}


class FakeExtractor:
    """Stands in for update_brief: reads the ingested document and writes a canned brief."""

    def __init__(
        self,
        predictions: dict[str, dict[str, Any]],
        *,
        delay: float = 0.0,
        failures: dict[str, list[BaseException]] | None = None,
    ) -> None:
        self.predictions = predictions
        self.delay = delay
        self.failures = failures or {}
        self.requests: list[UpdateBriefRequest] = []
        self.in_flight = 0
        self.max_in_flight = 0

    def workflow(self) -> Workflow:
        """Builds a fresh fake ``update_brief`` workflow bound to this extractor."""

        async def extract(node_input: UpdateBriefRequest, ctx: Context) -> dict[str, Any]:
            self.requests.append(node_input)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            try:
                await asyncio.sleep(self.delay)
                (entry,) = list_documents(ctx)
                text = await load_document_text(ctx, entry) or ""
                pending = self.failures.get(text)
                if pending:
                    raise pending.pop(0)
                ctx.state["company_brief"] = {
                    "company_name": None,
                    "time_span": None,
                    "region": None,
                    **self.predictions[text],
                }
                return {"stage": "done"}
            finally:
                self.in_flight -= 1

        return Workflow(
            name="update_brief", input_schema=UpdateBriefRequest, edges=[("START", extract)]
        )


async def test_each_label_is_ingested_extracted_and_scored() -> None:
    fake = FakeExtractor(PREDICTIONS)

    results = await fa_run.evaluate_labels(LABELS, update_brief=fake.workflow(), concurrency=2)

    assert [r.label.id for r in results] == ["clean-01", "missing-02"]
    assert all(r.error is None for r in results)
    assert [req.source for req in fake.requests] == ["documents", "documents"]
    assert results[1].predicted == {
        "company_name": "Northwind Traders",
        "time_span": "Q2 2026",
        "region": None,
    }
    scores = fa_run.aggregate(results)
    assert scores["company_name"] == FieldCounts(tp=2)
    assert scores["region"] == FieldCounts(tp=1, tn=1)
    assert fa_run.precision_failures(scores) == []


async def test_concurrency_is_bounded() -> None:
    labels = [
        LabeledBrief(id=f"clean-{i}", document=f"Doc {i}", expected=LABELS[0].expected)
        for i in range(6)
    ]
    fake = FakeExtractor({label.document: {} for label in labels}, delay=0.05)

    await fa_run.evaluate_labels(labels, update_brief=fake.workflow(), concurrency=2)

    assert fake.max_in_flight == 2


async def test_transient_errors_are_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fa_run, "RETRY_WAIT_SECONDS", 0.0)
    unavailable = genai_errors.ServerError(503, {"error": {"message": "unavailable"}})
    fake = FakeExtractor(PREDICTIONS, failures={LABELS[0].document: [unavailable]})

    (result,) = await fa_run.evaluate_labels(LABELS[:1], update_brief=fake.workflow())

    assert result.error is None
    assert result.predicted["company_name"] == "Acme Corp"
    assert len(fake.requests) == 2


async def test_a_failing_label_is_reported_and_scored_as_empty() -> None:
    fake = FakeExtractor(PREDICTIONS, failures={LABELS[1].document: [RuntimeError("boom")]})

    results = await fa_run.evaluate_labels(LABELS, update_brief=fake.workflow())

    assert results[0].error is None
    assert results[1].error == "RuntimeError: boom"
    assert results[1].predicted == dict.fromkeys(("company_name", "time_span", "region"))
    assert fa_run.aggregate(results)["company_name"] == FieldCounts(tp=1, fn=1)


def test_precision_failures_name_each_imprecise_field() -> None:
    scores = {
        "company_name": FieldCounts(tp=3),
        "time_span": FieldCounts(tp=2, fp=1),
        "region": FieldCounts(fn=2),
    }

    assert fa_run.precision_failures(scores) == ["time_span precision 0.67 < 1.00"]


def _write_labels(path: Path, labels: list[LabeledBrief]) -> None:
    path.write_text(
        "".join(
            json.dumps({"id": label.id, "document": label.document, "expected": label.expected})
            + "\n"
            for label in labels
        ),
        encoding="utf-8",
    )


def test_main_prints_the_table_and_passes_when_precise(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    labels_path = tmp_path / "labels.jsonl"
    _write_labels(labels_path, LABELS)
    fake = FakeExtractor(PREDICTIONS)

    code = fa_run.main(["--labels", str(labels_path), "--limit", "1"], update_brief=fake.workflow())

    out = capsys.readouterr().out
    assert code == 0
    assert "| field | tp | fp | fn | tn | precision | recall | f1 |" in out
    assert "| company_name | 1 | 0 | 0 | 0 | 1.00 | 1.00 | 1.00 |" in out
    assert len(fake.requests) == 1
    assert "PASS" in out


def test_main_fails_on_imprecise_or_errored_labels(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    labels_path = tmp_path / "labels.jsonl"
    _write_labels(labels_path, LABELS)
    guessed = {**PREDICTIONS, LABELS[1].document: {**LABELS[1].expected, "region": "Europe"}}

    code = fa_run.main(
        ["--labels", str(labels_path)], update_brief=FakeExtractor(guessed).workflow()
    )

    out = capsys.readouterr().out
    assert code == 1
    assert "region precision 0.50 < 1.00" in out
    assert "missing-02" in out and "region" in out
    assert "FAIL" in out


@pytest.mark.parametrize("argv", [["--concurrency", "0"], ["--limit", "0"], ["--limit", "x"]])
def test_cli_rejects_invalid_values(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        fa_run.main(argv, update_brief=FakeExtractor({}).workflow())
