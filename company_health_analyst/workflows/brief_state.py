"""Typed read access to the brief stored in session state, and its derived status.

``ctx.state`` holds plain JSON-compatible dicts so it persists in any session store; these
helpers are the one place that turns them back into the shared schemas.
"""

from collections.abc import Iterable
from typing import Any, Protocol

from google.genai import types

from company_health_analyst import state_keys as sk
from company_health_analyst.schemas import (
    MANDATORY_FIELDS,
    BriefStage,
    BriefStatus,
    CompanyBrief,
    ConflictDetail,
    DocumentEntry,
    FieldEvidence,
    MandatoryField,
)

NEXT_ACTION_RESOLVE_CONFLICTS = "resolve_conflicts"
NEXT_ACTION_EXTRACT_DOCUMENTS = "extract_documents"
NEXT_ACTION_PROVIDE_MISSING_FIELDS = "provide_missing_fields"
NEXT_ACTION_AWAIT_CONFIRMATION = "await_confirmation"
NEXT_ACTION_RUN_ANALYSIS = "run_analysis"
NEXT_ACTION_ANSWER_OR_RERUN = "answer_questions_or_rerun_after_brief_change"


class StateReader(Protocol):
    """The read side of ``ctx.state`` (satisfied by ADK ``State`` and plain dicts)."""

    def get(self, key: str, default: Any = None, /) -> Any:
        """Returns the value stored under ``key``, or ``default``."""
        ...


def read_brief(state: StateReader) -> CompanyBrief:
    """Returns the stored brief, or an empty one."""
    return CompanyBrief.model_validate(state.get(sk.COMPANY_BRIEF) or {})


def read_evidence(state: StateReader) -> dict[str, FieldEvidence]:
    """Returns the evidence backing each accepted brief field."""
    raw: dict[str, Any] = state.get(sk.BRIEF_EVIDENCE) or {}
    return {field: FieldEvidence.model_validate(value) for field, value in raw.items()}


def read_conflicts(state: StateReader) -> list[ConflictDetail]:
    """Returns the open mandatory-field conflicts."""
    raw: list[Any] = state.get(sk.BRIEF_CONFLICTS) or []
    return [ConflictDetail.model_validate(item) for item in raw]


def read_documents_index(state: StateReader) -> list[DocumentEntry]:
    """Returns the index of every ingested document."""
    raw: list[Any] = state.get(sk.DOCUMENTS) or []
    return [DocumentEntry.model_validate(item) for item in raw]


def field_value(brief: CompanyBrief, field: MandatoryField) -> str | None:
    """Returns a mandatory field's value, treating blank strings as missing."""
    value: str | None = getattr(brief, field)
    return value if value and value.strip() else None


def missing_fields(
    brief: CompanyBrief, conflicts: Iterable[ConflictDetail]
) -> list[MandatoryField]:
    """Returns mandatory fields that have neither a value nor an open conflict.

    A conflicted field is not "missing": candidate values exist and the user only has to
    choose, so it is reported through ``conflicts`` instead.
    """
    conflicted = {conflict.field for conflict in conflicts}
    return [
        field
        for field in MANDATORY_FIELDS
        if field_value(brief, field) is None and field not in conflicted
    ]


def compute_brief_status(state: StateReader, dropped_unverified: Iterable[str] = ()) -> BriefStatus:
    """Derives the deterministic brief status from session state.

    Args:
        state: Session state (``ctx.state``).
        dropped_unverified: Fields whose extracted value was discarded in this update.

    Returns:
        The BriefStatus the coordinator uses to decide its next step.
    """
    brief = read_brief(state)
    conflicts = read_conflicts(state)
    missing = missing_fields(brief, conflicts)
    pending = [doc.filename for doc in read_documents_index(state) if not doc.extracted]

    # Same priority as the coordinator's <brief_status> block: a pending confirmation card,
    # then conflicts, then missing fields, then a finished report, otherwise ready.
    stage: BriefStage
    if state.get(sk.AWAITING_CONFIRMATION) is True:
        stage, next_action = "awaiting_confirmation", NEXT_ACTION_AWAIT_CONFIRMATION
    elif conflicts:
        stage, next_action = "conflict", NEXT_ACTION_RESOLVE_CONFLICTS
    elif missing:
        stage = "intake"
        next_action = (
            NEXT_ACTION_EXTRACT_DOCUMENTS if pending else NEXT_ACTION_PROVIDE_MISSING_FIELDS
        )
    elif state.get(sk.IS_REPORT_CREATED) is True:
        stage, next_action = "reported", NEXT_ACTION_ANSWER_OR_RERUN
    else:
        stage, next_action = "ready", NEXT_ACTION_RUN_ANALYSIS

    return BriefStatus(
        stage=stage,
        next_action=next_action,
        missing_fields=missing,
        conflicts=conflicts,
        documents_pending=pending,
        brief_version=int(state.get(sk.BRIEF_VERSION) or 0),
        dropped_unverified=list(dict.fromkeys(dropped_unverified)),
    )


def content_text(content: types.Content | None) -> str:
    """Joins the visible text parts of a message (thoughts excluded)."""
    if content is None or not content.parts:
        return ""
    return "\n".join(part.text for part in content.parts if part.text and not part.thought)
