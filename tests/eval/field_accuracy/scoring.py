"""Per-field precision, recall and F1 for extracted company briefs.

Each mandatory field (``company_name``, ``time_span``, ``region``) is scored as a binary
retrieval decision with null-aware outcomes:

* label null, prediction null -> ``tn`` (correctly left empty)
* label null, prediction set -> ``fp`` (a hallucinated or guessed value)
* label set, prediction null -> ``fn`` (a missed value)
* label set, prediction equal -> ``tp``
* label set, prediction different -> ``fp`` + ``fn`` (wrong value claimed, right one missed)

Values are compared after :func:`normalise_value` (the verbatim-grounding normalisation plus
trimming of edge punctuation), and a label may list several acceptable spellings.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from company_health_analyst.schemas import MANDATORY_FIELDS, MandatoryField
from company_health_analyst.utils.verbatim import normalise

LABELS_PATH = Path(__file__).with_name("labels.jsonl")

type FlatBrief = dict[MandatoryField, str | None]
type ExpectedValue = str | Sequence[str] | None
type BriefLike = BaseModel | Mapping[str, Any] | Mapping[MandatoryField, Any] | None
"""A brief as a pydantic model, a plain or field-keyed dict, or None."""
type Label = Mapping[str, ExpectedValue] | Mapping[MandatoryField, ExpectedValue]
"""Expected values keyed by mandatory field name."""

_EDGE_PUNCTUATION = " \"'.,;:"


@dataclass(frozen=True, slots=True)
class FieldCounts:
    """Confusion counts for one field, with derived metrics.

    Precision is 1.0 when nothing was predicted (no false claims) and recall is 1.0 when
    nothing was expected, so a field that is correctly always empty scores perfectly.
    """

    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    def __add__(self, other: FieldCounts) -> FieldCounts:
        return FieldCounts(
            tp=self.tp + other.tp,
            fp=self.fp + other.fp,
            fn=self.fn + other.fn,
            tn=self.tn + other.tn,
        )

    @property
    def precision(self) -> float:
        """Share of predicted values that were correct."""
        predicted = self.tp + self.fp
        return self.tp / predicted if predicted else 1.0

    @property
    def recall(self) -> float:
        """Share of expected values that were found."""
        expected = self.tp + self.fn
        return self.tp / expected if expected else 1.0

    @property
    def f1(self) -> float:
        """Harmonic mean of precision and recall."""
        total = self.precision + self.recall
        return 2 * self.precision * self.recall / total if total else 0.0


@dataclass(frozen=True, slots=True)
class LabeledBrief:
    """One labelled example from ``labels.jsonl``.

    Attributes:
        id: Unique id, prefixed with its category (e.g. ``missing-03``).
        document: Source text handed to the extractor.
        expected: Expected value per mandatory field: a string, a list of acceptable
            spellings, or None when the field must stay empty.
        notes: Why the example exists.
    """

    id: str
    document: str
    expected: Mapping[MandatoryField, ExpectedValue]
    notes: str = ""


def _raw_value(value: Any) -> Any:
    """Unwraps ``FieldEvidence``-shaped values (``{"value": ...}``) to the value itself."""
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if isinstance(value, Mapping):
        return value.get("value")
    return value


def flatten_brief(brief: BriefLike) -> FlatBrief:
    """Reduces a brief to its stripped mandatory field values.

    Args:
        brief: A ``CompanyBrief``, a brief dict (values may be ``FieldEvidence`` dicts), or
            None.

    Returns:
        Every mandatory field mapped to its stripped string value, or None when absent or
        blank. Non-mandatory fields are dropped.
    """
    data: Mapping[str, Any] | Mapping[MandatoryField, Any]
    if brief is None:
        data = {}
    elif isinstance(brief, BaseModel):
        data = brief.model_dump()
    else:
        data = brief
    flat: FlatBrief = {}
    for name in MANDATORY_FIELDS:
        value = _raw_value(data.get(name))
        text = str(value).strip() if value is not None else ""
        flat[name] = text or None
    return flat


def normalise_value(value: str | None) -> str | None:
    """Normalises a field value for comparison; None for absent or blank values."""
    if value is None:
        return None
    normalised = normalise(value).strip(_EDGE_PUNCTUATION)
    return normalised or None


def _alternatives(expected: ExpectedValue) -> list[str]:
    if expected is None:
        return []
    if isinstance(expected, str):
        return [expected]
    return list(expected)


def values_match(predicted: str | None, expected: ExpectedValue) -> bool:
    """Tells whether a predicted value equals any acceptable expected spelling."""
    actual = normalise_value(predicted)
    if actual is None:
        return False
    return any(actual == normalise_value(alt) for alt in _alternatives(expected))


def field_outcomes(
    predicted: BriefLike,
    expected: Label,
) -> dict[MandatoryField, FieldCounts]:
    """Scores one predicted brief against its label, field by field.

    Args:
        predicted: The extracted brief.
        expected: The label; must contain every mandatory field (None when it must be empty).

    Returns:
        The confusion counts of each mandatory field for this example.

    Raises:
        ValueError: If the label omits a mandatory field.
    """
    missing = [name for name in MANDATORY_FIELDS if name not in expected]
    if missing:
        raise ValueError(f"Label is missing mandatory field(s): {', '.join(missing)}")
    flat = flatten_brief(predicted)
    outcomes: dict[MandatoryField, FieldCounts] = {}
    for name in MANDATORY_FIELDS:
        value = flat[name]
        has_label = any(normalise_value(alt) for alt in _alternatives(expected[name]))
        if not has_label:
            outcomes[name] = FieldCounts(fp=1) if value else FieldCounts(tn=1)
        elif value is None:
            outcomes[name] = FieldCounts(fn=1)
        elif values_match(value, expected[name]):
            outcomes[name] = FieldCounts(tp=1)
        else:
            outcomes[name] = FieldCounts(fp=1, fn=1)
    return outcomes


def score_briefs(
    pairs: Iterable[tuple[BriefLike, Label]],
) -> dict[MandatoryField, FieldCounts]:
    """Sums the per-field outcomes of ``(predicted, expected)`` pairs."""
    totals: dict[MandatoryField, FieldCounts] = {name: FieldCounts() for name in MANDATORY_FIELDS}
    for predicted, expected in pairs:
        for name, counts in field_outcomes(predicted, expected).items():
            totals[name] = totals[name] + counts
    return totals


def format_table(scores: Mapping[MandatoryField, FieldCounts]) -> str:
    """Renders the per-field scores as a Markdown table."""
    lines = [
        "| field | tp | fp | fn | tn | precision | recall | f1 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in MANDATORY_FIELDS:
        c = scores[name]
        lines.append(
            f"| {name} | {c.tp} | {c.fp} | {c.fn} | {c.tn} | "
            f"{c.precision:.2f} | {c.recall:.2f} | {c.f1:.2f} |"
        )
    return "\n".join(lines)


def _parse_label(raw: Any, line_number: int) -> LabeledBrief:
    if not isinstance(raw, dict):
        raise ValueError(f"line {line_number}: expected a JSON object")
    try:
        label_id, document, expected = raw["id"], raw["document"], raw["expected"]
    except KeyError as exc:
        raise ValueError(f"line {line_number}: missing key {exc}") from exc
    if not isinstance(expected, dict) or set(expected) != set(MANDATORY_FIELDS):
        raise ValueError(f"line {line_number}: expected must hold exactly {MANDATORY_FIELDS}")
    for name, value in expected.items():
        valid = value is None or isinstance(value, str)
        valid = valid or (isinstance(value, list) and all(isinstance(v, str) for v in value))
        if not valid:
            raise ValueError(f"line {line_number}: {name} must be a string, list or null")
    return LabeledBrief(
        id=str(label_id),
        document=str(document),
        expected={name: expected[name] for name in MANDATORY_FIELDS},
        notes=str(raw.get("notes", "")),
    )


def load_labels(path: Path = LABELS_PATH) -> list[LabeledBrief]:
    """Loads labelled briefs from a JSONL file.

    Args:
        path: The JSONL file; one object per line with ``id``, ``document``, ``expected``
            and optional ``notes``.

    Returns:
        The labelled briefs in file order.

    Raises:
        ValueError: If a line is not valid JSON or does not match the label format.
    """
    labels: list[LabeledBrief] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {number}: invalid JSON ({exc.msg})") from exc
        labels.append(_parse_label(raw, number))
    return labels
