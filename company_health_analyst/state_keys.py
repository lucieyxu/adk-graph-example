"""Session state keys shared across the coordinator, tools, workflows, and plugins.

Keys prefixed with ``temp:`` are invocation-scoped and never persisted to the session
store, which is where untrusted per-turn text (typed messages, extraction payloads) goes.
"""

COMPANY_BRIEF = "company_brief"
"""CompanyBrief dict; written ONLY by update_brief or the HITL override in the analysis."""

BRIEF_EVIDENCE = "brief_evidence"
"""dict[field, FieldEvidence dict] backing each accepted brief value."""

BRIEF_CONFLICTS = "brief_conflicts"
"""list[ConflictDetail dict] of unresolved mandatory-field disagreements."""

BRIEF_VERSION = "brief_version"
"""int incremented on every accepted brief mutation."""

DOCUMENTS = "documents"
"""list[DocumentEntry dict] for every ingested upload."""

DOCUMENT_OVERVIEWS = "document_overviews"
"""dict[filename, str] cache of LLM overviews produced by search_brief_documents."""

VALIDATION_CYCLES = "validation_cycles"
"""int count of answered HITL confirmation gates (cycle-scoped interrupt ids)."""

AWAITING_CONFIRMATION = "awaiting_confirmation"
"""bool True while a HITL confirmation card is pending."""

IS_REPORT_CREATED = "is_report_created"
REPORT_MARKDOWN = "report_markdown"
SEARCH_RESULTS = "search_results"

TEMP_TYPED_MESSAGE = "temp:typed_message"
"""Untrusted latest user message text for the current update_brief run."""

TEMP_EXTRACTION_TEXTS = "temp:extraction_texts"
"""dict[source, text] the specialist reads and quotes are verified against."""

TEMP_UPDATE_MODE = "temp:update_mode"
"""'extract' or 'edit' routing decision for the current update_brief run."""
