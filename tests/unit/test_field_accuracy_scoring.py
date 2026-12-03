"""Unit tests for the field-accuracy scoring of extracted company briefs."""

from pathlib import Path

import pytest

from company_health_analyst.schemas import MANDATORY_FIELDS, CompanyBrief
from company_health_analyst.utils.verbatim import quote_is_in
from tests.eval.field_accuracy.scoring import (
    LABELS_PATH,
    FieldCounts,
    field_outcomes,
    flatten_brief,
    format_table,
    load_labels,
    normalise_value,
    score_briefs,
    values_match,
)

LABEL = {"company_name": "Acme Corp", "time_span": "FY2025", "region": None}


# --------------------------------------------------------------------------- flatten_brief


def test_flatten_brief_accepts_models_dicts_evidence_and_none() -> None:
    assert flatten_brief(None) == dict.fromkeys(MANDATORY_FIELDS)
    assert flatten_brief(CompanyBrief(company_name="Acme Corp", region="  ")) == {
        "company_name": "Acme Corp",
        "time_span": None,
        "region": None,
    }
    assert flatten_brief(
        {
            "company_name": {"value": "Acme Corp", "quote": "Acme Corp", "source": "a.md"},
            "time_span": " FY2025 ",
            "focus_notes": "ignored",
        }
    ) == {"company_name": "Acme Corp", "time_span": "FY2025", "region": None}


def test_normalise_value_folds_typography_case_and_edge_punctuation() -> None:
    assert normalise_value("\u201cWingtip\u00a0Toys, Inc.\u201d") == "wingtip toys, inc"
    assert normalise_value("Q3\u2013Q4 2025") == "q3-q4 2025"
    assert normalise_value("  ") is None
    assert normalise_value(None) is None


def test_values_match_accepts_any_listed_alternative() -> None:
    assert values_match("EMEA", ["Europe, Middle East and Africa", "emea"])
    assert values_match("Q3-Q4 2025", "Q3\u2013Q4 2025")
    assert not values_match("FY2024", "FY2025")
    assert not values_match(None, "FY2025")


# --------------------------------------------------------------------------- field_outcomes


def test_exact_and_normalised_matches_are_true_positives() -> None:
    outcomes = field_outcomes({"company_name": "ACME CORP.", "time_span": "fy2025"}, LABEL)

    assert outcomes["company_name"] == FieldCounts(tp=1)
    assert outcomes["time_span"] == FieldCounts(tp=1)
    assert outcomes["region"] == FieldCounts(tn=1)


def test_value_where_label_is_null_is_a_false_positive() -> None:
    outcomes = field_outcomes({**LABEL, "region": "Europe"}, LABEL)

    assert outcomes["region"] == FieldCounts(fp=1)


def test_missing_value_is_a_false_negative() -> None:
    outcomes = field_outcomes({"company_name": "Acme Corp"}, LABEL)

    assert outcomes["time_span"] == FieldCounts(fn=1)


def test_wrong_value_is_both_a_false_positive_and_a_false_negative() -> None:
    outcomes = field_outcomes({**LABEL, "time_span": "FY2024"}, LABEL)

    assert outcomes["time_span"] == FieldCounts(fp=1, fn=1)


def test_field_outcomes_rejects_labels_missing_a_mandatory_field() -> None:
    with pytest.raises(ValueError, match="region"):
        field_outcomes({}, {"company_name": "Acme Corp", "time_span": "FY2025"})


# --------------------------------------------------------------------------- metrics


def test_counts_add_and_derive_precision_recall_f1() -> None:
    counts = FieldCounts(tp=3, fp=1, fn=2, tn=4) + FieldCounts(tp=1, tn=1)

    assert counts == FieldCounts(tp=4, fp=1, fn=2, tn=5)
    assert counts.precision == pytest.approx(0.8)
    assert counts.recall == pytest.approx(4 / 6)
    assert counts.f1 == pytest.approx(2 * 0.8 * (4 / 6) / (0.8 + 4 / 6))


def test_metrics_without_predictions_or_positives_are_vacuously_perfect() -> None:
    assert FieldCounts(tn=3).precision == 1.0
    assert FieldCounts(tn=3).recall == 1.0
    assert FieldCounts(tn=3).f1 == 1.0
    assert FieldCounts(fn=2).precision == 1.0
    assert FieldCounts(fn=2).recall == 0.0
    assert FieldCounts(fn=2).f1 == 0.0


def test_score_briefs_aggregates_per_field() -> None:
    scores = score_briefs(
        [
            (LABEL, LABEL),
            ({**LABEL, "region": "Europe"}, LABEL),
            ({"company_name": "Acme Corp"}, LABEL),
        ]
    )

    assert scores["company_name"] == FieldCounts(tp=3)
    assert scores["time_span"] == FieldCounts(tp=2, fn=1)
    assert scores["region"] == FieldCounts(fp=1, tn=2)


def test_format_table_lists_every_field_with_metrics() -> None:
    table = format_table(score_briefs([({**LABEL, "region": "Europe"}, LABEL)]))
    lines = table.splitlines()

    assert lines[0] == "| field | tp | fp | fn | tn | precision | recall | f1 |"
    assert lines[2] == "| company_name | 1 | 0 | 0 | 0 | 1.00 | 1.00 | 1.00 |"
    assert lines[4] == "| region | 0 | 1 | 0 | 0 | 0.00 | 1.00 | 0.00 |"
    assert len(lines) == 2 + len(MANDATORY_FIELDS)


# --------------------------------------------------------------------------- labels.jsonl


def test_labels_cover_the_required_cases_and_are_grounded() -> None:
    labels = load_labels(LABELS_PATH)

    assert len(labels) == 10
    assert len({label.id for label in labels}) == 10
    for label in labels:
        assert set(label.expected) == set(MANDATORY_FIELDS), label.id
        for name, value in label.expected.items():
            alternatives = [value] if isinstance(value, str) else value or []
            # Every expected value must be quotable from the document, as update_brief requires.
            assert any(quote_is_in(label.document, alt) for alt in alternatives) or not value, (
                label.id,
                name,
            )
    nulls = sum(value is None for label in labels for value in label.expected.values())
    assert nulls >= 5
    categories = {label.id.rsplit("-", 1)[0] for label in labels}
    assert {"clean", "missing", "conflict", "typography", "ambiguous-geo"} <= categories


def test_load_labels_rejects_malformed_lines(tmp_path: Path) -> None:
    path = tmp_path / "labels.jsonl"
    path.write_text('{"id": "x", "document": "d"}\n', encoding="utf-8")

    with pytest.raises(ValueError, match="line 1"):
        load_labels(path)
