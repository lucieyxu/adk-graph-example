from typing import Literal

from pydantic import BaseModel, Field


class PipelineInput(BaseModel):
    """Arguments the coordinator passes when invoking the analysis pipeline tool.

    These field descriptions become the tool's function declaration, so they are
    read by the root agent's model when it decides how to call the pipeline.
    """

    company_name: str = Field(description="Name of the company to analyze.")
    time_span: str = Field(
        description="Target analysis timeframe (e.g., 'last year', 'Q2 2026', 'FY2025')."
    )
    region: str = Field(
        description="Target geographical focus/region (e.g., 'US', 'Europe', 'Global')."
    )


class IntakeValidationResponse(BaseModel):
    """User response when validating captured intake parameters.

    Booleans here are rendered as checkboxes that the ADK Web UI starts unticked and
    submits on every Submit, whatever default is declared on the field. The only safe
    meaning for a boolean is therefore one where ``False`` is what pressing Submit
    untouched should mean -- hence ``cancel`` rather than an ``approved`` flag, which
    would arrive as ``False`` on every submission and decline every run.
    """

    company_name: str | None = Field(
        default=None,
        description="Name of the company to analyze (leave blank to keep captured value).",
    )
    time_span: str | None = Field(
        default=None,
        description="Target analysis timeframe (leave blank to keep captured value).",
    )
    region: str | None = Field(
        default=None,
        description="Target geographical focus/region (leave blank to keep captured value).",
    )
    summary: str | None = Field(
        default=None, description="Natural language summary of the analysis request."
    )
    cancel: bool = Field(
        default=False,
        description=(
            "Tick to cancel this analysis without running it. "
            "Leave unticked and press Submit to proceed."
        ),
    )


class SearchResultItem(BaseModel):
    title: str
    snippet: str
    url: str | None = None
    source_type: str  # 'web' or 'internal'


# --------------------------------------------------------------------------------------
# Hardened V2 contracts. These are the shared interfaces between the coordinator, the
# single-path ``update_brief`` write workflow, the document service, and the analysis
# workflow. Field descriptions on tool input schemas become function declarations.
# --------------------------------------------------------------------------------------

MandatoryField = Literal["company_name", "time_span", "region"]
"""Brief fields that must be present, grounded, and conflict-free before analysis runs."""

MANDATORY_FIELDS: tuple[MandatoryField, ...] = ("company_name", "time_span", "region")


class UpdateBriefRequest(BaseModel):
    """Input to the ``update_brief`` workflow tool.

    The coordinator only says WHERE new brief information lives; it never passes brief
    values itself. The workflow reads the uploaded documents or the latest user message
    and extracts grounded values with a specialist agent.
    """

    source: Literal["documents", "message"] = Field(
        description=(
            "'documents' when the user uploaded or referenced files that describe the "
            "brief; 'message' when the user typed brief details or an edit in chat."
        )
    )


class RunAnalysisRequest(BaseModel):
    """Trigger-only input to the ``run_company_health_analysis`` workflow tool.

    Brief values are read from session state by the workflow, never from tool arguments,
    so the coordinator cannot invent or drift parameters.
    """

    reason: str | None = Field(
        default=None,
        description="Optional one-line reason for running (e.g. 'first run', 'rerun after edit').",
    )


class CompanyBrief(BaseModel):
    """The canonical brief stored in ``ctx.state['company_brief']``."""

    company_name: str | None = None
    time_span: str | None = None
    region: str | None = None
    focus_notes: str | None = None


class FieldEvidence(BaseModel):
    """A single extracted value together with the verbatim quote that grounds it."""

    value: str = Field(description="Normalised value for the field.")
    quote: str = Field(description="Exact, word-for-word quote from the source text.")
    source: str = Field(description="Filename of the source document, or 'message'.")


class ExtractorOutput(BaseModel):
    """Structured output of ``brief_extractor``. Unknown fields MUST stay null."""

    company_name: list[FieldEvidence] = Field(default_factory=list)
    time_span: list[FieldEvidence] = Field(default_factory=list)
    region: list[FieldEvidence] = Field(default_factory=list)
    focus_notes: str | None = None


class BriefPatch(BaseModel):
    """Structured output of ``brief_editor``: only the fields the user asked to change."""

    company_name: FieldEvidence | None = None
    time_span: FieldEvidence | None = None
    region: FieldEvidence | None = None
    focus_notes: str | None = None


class ConflictDetail(BaseModel):
    """Two or more grounded sources disagree on a mandatory field."""

    field: MandatoryField
    candidates: list[FieldEvidence]


BriefStage = Literal["intake", "conflict", "ready", "awaiting_confirmation", "reported"]


class BriefStatus(BaseModel):
    """Deterministic summary of the brief returned by ``update_brief`` and rendered into
    the coordinator's ``<brief_status>`` block."""

    stage: BriefStage
    next_action: str
    missing_fields: list[MandatoryField] = Field(default_factory=list)
    conflicts: list[ConflictDetail] = Field(default_factory=list)
    documents_pending: list[str] = Field(default_factory=list)
    brief_version: int = 0
    dropped_unverified: list[str] = Field(
        default_factory=list,
        description="Fields whose extracted quote was not found verbatim and was discarded.",
    )


class DocumentEntry(BaseModel):
    """Lightweight index entry for an uploaded document kept in ``ctx.state['documents']``.

    The document text itself lives in the artifact service under ``doc_id``.
    """

    doc_id: str
    filename: str
    char_count: int
    truncated: bool = False
    extracted: bool = False
