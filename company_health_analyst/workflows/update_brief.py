"""Single-path write workflow: the only code path that mutates the company brief.

The coordinator calls this workflow as the ``update_brief`` tool with nothing but the
*source* of new information. Brief values are produced by an isolated specialist agent,
then admitted to session state only if every value is backed by a verbatim quote from the
source it cites::

    START -> collect_brief_input --extract--> read_documents --extract--> brief_extractor -> apply_extraction
                                 --edit-----> brief_editor -> apply_edit
                                 --noop-----> finish_without_changes <--noop-- read_documents

Untrusted text (documents, the typed message) lives only in ``temp:`` state, which ADK
never persists, and reaches the specialists through ``inject_specialist_payload``.
"""

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from google.adk import Event, Workflow
from google.adk.agents.context import Context
from google.adk.events.event_actions import EventActions
from google.genai import types

from company_health_analyst import state_keys as sk
from company_health_analyst.errors import UserFacingToolError
from company_health_analyst.schemas import (
    MANDATORY_FIELDS,
    BriefPatch,
    BriefStatus,
    ConflictDetail,
    DocumentEntry,
    ExtractorOutput,
    FieldEvidence,
    MandatoryField,
    UpdateBriefRequest,
)
from company_health_analyst.subagents import brief_editor, brief_extractor
from company_health_analyst.utils.verbatim import normalise, quote_is_in
from company_health_analyst.workflows.brief_state import (
    compute_brief_status,
    content_text,
    field_value,
    missing_fields,
    read_brief,
    read_conflicts,
    read_documents_index,
    read_evidence,
)
from company_health_analyst.workflows.specialist_payload import MESSAGE_SOURCE

logger = logging.getLogger(__name__)

UPDATE_BRIEF_TOOL_NAME = "update_brief"

ROUTE_EXTRACT = "extract"
ROUTE_EDIT = "edit"
ROUTE_NOOP = "noop"

SPECIALIST_TRIGGER = "Process the wrapped sources according to your instructions."
"""Placeholder node input for the specialists; their real input is injected from temp: state."""

_LEGACY_SOURCE = "brief"
"""Evidence source for a brief value stored without evidence (e.g. seeded state)."""


def _route(route: str, output: Any) -> Event:
    """Builds a routed node event."""
    return Event(output=output, actions=EventActions(route=route))


async def collect_brief_input(node_input: UpdateBriefRequest, ctx: Context) -> Event:
    """Captures the latest user message into temp: state and picks extract vs. edit.

    Routing:
      - ``source='documents'``, or a message while mandatory fields are still missing:
        extract from unread documents plus the message.
      - A message once every field is filled or awaiting a conflict choice: edit.
      - An empty message: nothing to do.

    Args:
        node_input: The validated tool request (only says where the information is).
        ctx: The workflow context.

    Returns:
        An event routed to ``extract``, ``edit`` or ``noop``.
    """
    typed = content_text(ctx.user_content).strip()
    ctx.state[sk.TEMP_TYPED_MESSAGE] = typed

    brief = read_brief(ctx.state)
    missing = missing_fields(brief, read_conflicts(ctx.state))

    if node_input.source == "message" and not typed:
        mode = ROUTE_NOOP
    elif node_input.source == "message" and not missing:
        mode = ROUTE_EDIT
        ctx.state[sk.TEMP_EXTRACTION_TEXTS] = {MESSAGE_SOURCE: typed}
    else:
        mode = ROUTE_EXTRACT
    ctx.state[sk.TEMP_UPDATE_MODE] = mode
    logger.info("update_brief: source=%s mode=%s missing=%s", node_input.source, mode, missing)
    return _route(mode, SPECIALIST_TRIGGER)


def _source_key(entry: DocumentEntry, taken: Mapping[str, str]) -> str:
    """Returns the source key a document is cited by; disambiguates repeated filenames."""
    if entry.filename not in taken and entry.filename != MESSAGE_SOURCE:
        return entry.filename
    return f"{entry.filename}#{entry.doc_id}"


def _part_text(part: types.Part) -> str:
    """Extracts text from a stored artifact part."""
    if part.text is not None:
        return part.text
    if part.inline_data is not None and part.inline_data.data is not None:
        return part.inline_data.data.decode("utf-8", errors="replace")
    return ""


async def read_documents(ctx: Context) -> Event:
    """Loads unread documents and the typed message into ``temp:extraction_texts``.

    Args:
        ctx: The workflow context.

    Returns:
        An event routed to ``extract`` when there is text to read, else ``noop``.

    Raises:
        UserFacingToolError: If documents are pending but no artifact service is configured.
    """
    texts: dict[str, str] = {}
    for entry in read_documents_index(ctx.state):
        if entry.extracted:
            continue
        try:
            part = await ctx.load_artifact(entry.doc_id)
        except ValueError as exc:
            raise UserFacingToolError(
                "I couldn't open the uploaded documents right now. Please try again, or "
                "type the brief details in chat."
            ) from exc
        if part is None:
            logger.warning("Document %s (%s) has no stored artifact.", entry.doc_id, entry.filename)
            continue
        texts[_source_key(entry, texts)] = _part_text(part)

    typed: str = ctx.state.get(sk.TEMP_TYPED_MESSAGE) or ""
    if typed.strip():
        texts[MESSAGE_SOURCE] = typed
    ctx.state[sk.TEMP_EXTRACTION_TEXTS] = texts

    if not texts:
        return _route(ROUTE_NOOP, SPECIALIST_TRIGGER)
    logger.info("update_brief: extracting from %d source(s).", len(texts))
    return _route(ROUTE_EXTRACT, SPECIALIST_TRIGGER)


def _is_grounded(evidence: FieldEvidence, texts: Mapping[str, str]) -> bool:
    """True when the evidence quote appears verbatim in the source it cites."""
    source_text = texts.get(evidence.source)
    return (
        source_text is not None
        and bool(evidence.value.strip())
        and quote_is_in(source_text, evidence.quote)
    )


def _dedupe(candidates: Iterable[FieldEvidence]) -> list[FieldEvidence]:
    """Keeps the first candidate per normalised value."""
    seen: dict[str, FieldEvidence] = {}
    for candidate in candidates:
        seen.setdefault(normalise(candidate.value), candidate)
    return list(seen.values())


class _BriefDraft:
    """Mutable working copy of the brief, its evidence and conflicts for one update."""

    def __init__(self, ctx: Context) -> None:
        self.brief = read_brief(ctx.state)
        self.evidence = read_evidence(ctx.state)
        self.conflicts: dict[str, ConflictDetail] = {
            conflict.field: conflict for conflict in read_conflicts(ctx.state)
        }
        self._before = self._snapshot()

    def _snapshot(self) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        return (
            self.brief.model_dump(),
            {field: ev.model_dump() for field, ev in self.evidence.items()},
            self._conflict_dumps(),
        )

    def _conflict_dumps(self) -> list[dict[str, Any]]:
        return [
            self.conflicts[field].model_dump()
            for field in MANDATORY_FIELDS
            if field in self.conflicts
        ]

    def accepted(self, field: MandatoryField) -> list[FieldEvidence]:
        """Returns what is currently on record for a field: conflict candidates or its value."""
        if field in self.conflicts:
            return list(self.conflicts[field].candidates)
        value = field_value(self.brief, field)
        if value is None:
            return []
        return [
            self.evidence.get(field) or FieldEvidence(value=value, quote=value, source=_LEGACY_SOURCE)
        ]

    def set_value(self, field: MandatoryField, evidence: FieldEvidence) -> None:
        """Accepts one grounded value and resolves any conflict on the field."""
        self.brief = self.brief.model_copy(update={field: evidence.value})
        self.evidence[field] = evidence
        self.conflicts.pop(field, None)

    def set_conflict(self, field: MandatoryField, candidates: list[FieldEvidence]) -> None:
        """Records disagreeing grounded candidates; the field stays empty until resolved."""
        self.brief = self.brief.model_copy(update={field: None})
        self.evidence.pop(field, None)
        self.conflicts[field] = ConflictDetail(field=field, candidates=candidates)

    def set_focus_notes(self, notes: str | None) -> None:
        """Updates the free-text focus notes when new notes are provided."""
        if notes and notes.strip():
            self.brief = self.brief.model_copy(update={"focus_notes": notes.strip()})

    def commit(self, ctx: Context) -> None:
        """Writes the draft back and bumps ``brief_version`` if anything changed."""
        if self._snapshot() == self._before:
            return
        ctx.state[sk.COMPANY_BRIEF] = self.brief.model_dump()
        ctx.state[sk.BRIEF_EVIDENCE] = {f: ev.model_dump() for f, ev in self.evidence.items()}
        ctx.state[sk.BRIEF_CONFLICTS] = self._conflict_dumps()
        ctx.state[sk.BRIEF_VERSION] = int(ctx.state.get(sk.BRIEF_VERSION) or 0) + 1


def _mark_documents_extracted(ctx: Context, texts: Mapping[str, str]) -> None:
    """Flags every document whose text was handed to the extractor."""
    entries = read_documents_index(ctx.state)
    changed = False
    for entry in entries:
        if not entry.extracted and (
            entry.filename in texts or f"{entry.filename}#{entry.doc_id}" in texts
        ):
            entry.extracted = True
            changed = True
    if changed:
        ctx.state[sk.DOCUMENTS] = [entry.model_dump() for entry in entries]


async def apply_extraction(node_input: Any, ctx: Context) -> BriefStatus:
    """Admits only verbatim-grounded extractor values and flags disagreements.

    For each mandatory field, a value is kept only if its quote appears word for word in
    the source it cites. Grounded values are merged with what is already on record: one
    distinct value is accepted, several distinct values become a ``ConflictDetail``.

    Args:
        node_input: The ``ExtractorOutput`` dict produced by ``brief_extractor``.
        ctx: The workflow context.

    Returns:
        The resulting BriefStatus, which is the ``update_brief`` tool result.
    """
    output = ExtractorOutput.model_validate(node_input) if node_input else ExtractorOutput()
    texts: Mapping[str, str] = ctx.state.get(sk.TEMP_EXTRACTION_TEXTS) or {}
    draft = _BriefDraft(ctx)
    dropped: list[str] = []

    for field in MANDATORY_FIELDS:
        grounded: list[FieldEvidence] = []
        for evidence in getattr(output, field):
            if _is_grounded(evidence, texts):
                grounded.append(evidence)
            else:
                dropped.append(field)
                logger.warning(
                    "Dropped unverified %s=%r (source=%r).", field, evidence.value, evidence.source
                )
        if not grounded:
            continue
        candidates = _dedupe([*draft.accepted(field), *grounded])
        if len(candidates) == 1:
            draft.set_value(field, candidates[0])
        else:
            draft.set_conflict(field, candidates)

    draft.set_focus_notes(output.focus_notes)
    draft.commit(ctx)
    _mark_documents_extracted(ctx, texts)
    return compute_brief_status(ctx.state, dropped)


async def apply_edit(node_input: Any, ctx: Context) -> BriefStatus:
    """Applies the editor's patch, keeping only edits quoted verbatim from the message.

    A grounded edit overrides the field outright and resolves any open conflict on it:
    the user's explicit choice wins over disagreeing documents.

    Args:
        node_input: The ``BriefPatch`` dict produced by ``brief_editor``.
        ctx: The workflow context.

    Returns:
        The resulting BriefStatus, which is the ``update_brief`` tool result.
    """
    patch = BriefPatch.model_validate(node_input) if node_input else BriefPatch()
    texts: Mapping[str, str] = ctx.state.get(sk.TEMP_EXTRACTION_TEXTS) or {}
    message_only = {MESSAGE_SOURCE: texts.get(MESSAGE_SOURCE, "")}
    draft = _BriefDraft(ctx)
    dropped: list[str] = []

    for field in MANDATORY_FIELDS:
        evidence: FieldEvidence | None = getattr(patch, field)
        if evidence is None:
            continue
        # The editor only ever sees the typed message, so that is the only valid source.
        evidence = evidence.model_copy(update={"source": MESSAGE_SOURCE})
        if _is_grounded(evidence, message_only):
            draft.set_value(field, evidence)
        else:
            dropped.append(field)
            logger.warning("Dropped unverified edit %s=%r.", field, evidence.value)

    draft.set_focus_notes(patch.focus_notes)
    draft.commit(ctx)
    return compute_brief_status(ctx.state, dropped)


async def finish_without_changes(ctx: Context) -> BriefStatus:
    """Reports the unchanged brief status when there was nothing to read.

    Args:
        ctx: The workflow context.

    Returns:
        The current BriefStatus.
    """
    return compute_brief_status(ctx.state)


update_brief_workflow = Workflow(
    name=UPDATE_BRIEF_TOOL_NAME,
    description=(
        "The ONLY way to change the company brief (company_name, time_span, region, focus "
        "notes). Call it whenever the user uploads or references brief documents "
        "(source='documents') or types brief details or a change to a field "
        "(source='message'). Do not pass brief values: the tool reads the documents or the "
        "user's latest message itself and keeps only values quoted verbatim from them. "
        "Returns the brief status: stage, missing_fields, conflicts between sources, "
        "documents still pending, and any values dropped because they could not be verified."
    ),
    input_schema=UpdateBriefRequest,
    edges=[
        ("START", collect_brief_input),
        (
            collect_brief_input,
            {
                ROUTE_EXTRACT: read_documents,
                ROUTE_EDIT: brief_editor,
                ROUTE_NOOP: finish_without_changes,
            },
        ),
        (
            read_documents,
            {ROUTE_EXTRACT: brief_extractor, ROUTE_NOOP: finish_without_changes},
        ),
        (brief_extractor, apply_extraction),
        (brief_editor, apply_edit),
    ],
)

