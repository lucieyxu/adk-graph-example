"""Unit tests for the ``search_brief_documents`` root tool.

Documents are ingested into a real in-memory artifact service and the LLM is replaced with
a scripted ``StructuredGenerator`` fake, so the tool's artifact loading, caching, filtering
and error boundary run for real without network access.
"""

import asyncio
import os
from typing import Any
from unittest.mock import patch

import pytest

os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "1")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "test-project")
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", "global")

from google.adk.agents.context import Context
from google.adk.agents.invocation_context import InvocationContext
from google.adk.artifacts import InMemoryArtifactService
from google.adk.sessions import InMemorySessionService
from google.adk.tools.function_tool import FunctionTool
from google.genai import errors as genai_errors
from pydantic import BaseModel

from company_health_analyst import state_keys, tools
from company_health_analyst.schemas import DocumentEntry
from company_health_analyst.services import document_service
from company_health_analyst.services.document_service import (
    UNVERIFIED_PASSAGES_NOTE,
    OverviewOutput,
    Passage,
    PassageCandidates,
    ingest_document,
)
from company_health_analyst.tools import search_brief_documents

BRIEF_TEXT = "Account brief for Acme Corp covering the EMEA region in fiscal year 2025."
NOTES_TEXT = "Call notes: Northwind expansion is out of scope for this review."


class FakeGenerator:
    """Scripted ``StructuredGenerator``; optionally sleeps to simulate a slow model."""

    def __init__(self, *responses: BaseModel | Exception, delay_s: float = 0.0) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []
        self.delay_s = delay_s

    async def generate[T: BaseModel](self, prompt: str, schema: type[T]) -> T:
        self.prompts.append(prompt)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if not self.responses:
            raise AssertionError("Generator called more times than scripted.")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        assert isinstance(response, schema)
        return response


async def _context(state: dict[str, Any] | None = None) -> Context:
    """Builds a real ADK Context backed by in-memory session and artifact services."""
    session_service = InMemorySessionService()
    session = await session_service.create_session(
        app_name="company_health_analyst", user_id="user", state=state or {}
    )
    return Context(
        InvocationContext(
            session_service=session_service,
            artifact_service=InMemoryArtifactService(),
            invocation_id="inv-1",
            session=session,
        )
    )


async def _context_with_documents() -> Context:
    ctx = await _context()
    await ingest_document(ctx, "brief.md", BRIEF_TEXT)
    await ingest_document(ctx, "notes.txt", NOTES_TEXT)
    return ctx


def _use(generator: FakeGenerator) -> Any:
    """Patches the default generator the document service falls back to."""
    return patch.object(document_service, "default_generator", return_value=generator)


# --- Excerpts -----------------------------------------------------------------


async def test_excerpts_load_every_document_from_artifacts() -> None:
    """Without a filename, all ingested documents are loaded from the artifact store."""
    ctx = await _context_with_documents()
    generator = FakeGenerator(
        PassageCandidates(passages=[Passage(filename="brief.md", quote="the EMEA region")])
    )

    with _use(generator):
        result = await search_brief_documents("Which region?", ctx)

    assert result["mode"] == "excerpts"
    assert result["passages"] == [{"filename": "brief.md", "quote": "the EMEA region"}]
    assert "note" not in result
    (prompt,) = generator.prompts
    assert BRIEF_TEXT in prompt and NOTES_TEXT in prompt


async def test_excerpts_restricted_to_requested_filename() -> None:
    """A filename restricts the search to that one document."""
    ctx = await _context_with_documents()
    generator = FakeGenerator(PassageCandidates(passages=[]))

    with _use(generator):
        result = await search_brief_documents("scope", ctx, filename="notes.txt")

    assert result["passages"] == []
    (prompt,) = generator.prompts
    assert NOTES_TEXT in prompt and BRIEF_TEXT not in prompt


async def test_excerpts_drop_unverified_quotes_with_note() -> None:
    """Hallucinated passages never reach the coordinator; a note explains the gap."""
    ctx = await _context_with_documents()
    generator = FakeGenerator(
        PassageCandidates(
            passages=[
                Passage(filename="brief.md", quote="fiscal year 2025"),
                Passage(filename="brief.md", quote="fiscal year 2024"),
            ]
        )
    )

    with _use(generator):
        result = await search_brief_documents("Which year?", ctx)

    assert result["passages"] == [{"filename": "brief.md", "quote": "fiscal year 2025"}]
    assert result["note"] == UNVERIFIED_PASSAGES_NOTE


async def test_excerpts_require_a_query() -> None:
    """Excerpt mode with a blank query returns a recoverable error without a model call."""
    ctx = await _context_with_documents()
    generator = FakeGenerator()

    with _use(generator):
        result = await search_brief_documents("   ", ctx)

    assert "error" in result
    assert generator.prompts == []


# --- Overview -----------------------------------------------------------------


async def test_overview_is_cached_in_state_and_reused() -> None:
    """The first overview call summarises and caches; the second reuses the cache."""
    ctx = await _context_with_documents()
    generator = FakeGenerator(OverviewOutput(summary="A brief for Acme Corp.", key_quotes=[]))

    with _use(generator):
        first = await search_brief_documents("", ctx, filename="brief.md", mode="overview")
        second = await search_brief_documents("", ctx, filename="brief.md", mode="overview")

    assert first == second
    assert first["mode"] == "overview"
    assert "A brief for Acme Corp." in first["overviews"]["brief.md"]
    assert len(generator.prompts) == 1
    assert ctx.state[state_keys.DOCUMENT_OVERVIEWS]["brief.md"] == first["overviews"]["brief.md"]
    assert state_keys.DOCUMENT_OVERVIEWS in ctx.actions.state_delta


async def test_overview_of_all_documents_only_summarises_uncached() -> None:
    """Cached overviews are reused while missing ones are generated."""
    ctx = await _context_with_documents()
    ctx.state[state_keys.DOCUMENT_OVERVIEWS] = {"brief.md": "cached brief overview"}
    generator = FakeGenerator(OverviewOutput(summary="Call notes overview.", key_quotes=[]))

    with _use(generator):
        result = await search_brief_documents("", ctx, mode="overview")

    assert result["overviews"]["brief.md"] == "cached brief overview"
    assert "Call notes overview." in result["overviews"]["notes.txt"]
    assert len(generator.prompts) == 1


# --- Error boundary -----------------------------------------------------------


async def test_unknown_filename_lists_available_files() -> None:
    """An unknown filename returns an error naming the files that do exist."""
    ctx = await _context_with_documents()
    generator = FakeGenerator()

    with _use(generator):
        result = await search_brief_documents("q", ctx, filename="report.pdf")

    assert set(result) == {"error"}
    assert "report.pdf" in result["error"]
    assert "brief.md" in result["error"] and "notes.txt" in result["error"]
    assert generator.prompts == []


async def test_no_documents_returns_helpful_error() -> None:
    """With nothing uploaded, the tool tells the coordinator to ask for an upload."""
    ctx = await _context()
    result = await search_brief_documents("q", ctx)
    assert set(result) == {"error"}
    assert "upload" in result["error"].lower()


async def test_missing_artifact_returns_error() -> None:
    """An indexed document whose artifact is gone yields an error, not a crash."""
    ctx = await _context(
        state={
            state_keys.DOCUMENTS: [
                DocumentEntry(doc_id="doc_gone", filename="gone.md", char_count=10).model_dump()
            ]
        }
    )
    result = await search_brief_documents("q", ctx)
    assert set(result) == {"error"}
    assert "gone.md" in result["error"]


async def test_timeout_returns_error_instead_of_raising() -> None:
    """A slow model call is cancelled and reported as a user-facing timeout."""
    ctx = await _context_with_documents()
    generator = FakeGenerator(PassageCandidates(passages=[]), delay_s=5)

    with _use(generator), patch.object(tools, "DOCUMENT_SEARCH_TIMEOUT_S", 0.05):
        result = await search_brief_documents("q", ctx)

    assert set(result) == {"error"}
    assert "longer than" in result["error"]


async def test_model_api_error_is_contained() -> None:
    """Model service failures become a short error with no stack trace or raw payload."""
    ctx = await _context_with_documents()
    generator = FakeGenerator(
        genai_errors.ClientError(403, {"error": {"message": "secret-internal-detail"}})
    )

    with _use(generator):
        result = await search_brief_documents("q", ctx)

    assert set(result) == {"error"}
    assert "Traceback" not in result["error"]
    assert "secret-internal-detail" not in result["error"]


async def test_unexpected_bugs_still_propagate() -> None:
    """Programming errors are not swallowed by the typed error boundary."""
    ctx = await _context_with_documents()
    generator = FakeGenerator(RuntimeError("bug"))

    with _use(generator), pytest.raises(RuntimeError):
        await search_brief_documents("q", ctx)


# --- Declaration --------------------------------------------------------------


def test_tool_declaration_exposes_only_model_arguments() -> None:
    """The model sees query, filename and a two-value mode enum, never the context."""
    declaration = FunctionTool(search_brief_documents)._get_declaration()
    assert declaration is not None
    assert declaration.name == "search_brief_documents"
    assert declaration.description and "verbatim" in declaration.description.lower()
    schema = declaration.parameters_json_schema
    assert isinstance(schema, dict)
    assert set(schema["properties"]) == {"query", "filename", "mode"}
    assert schema["properties"]["mode"]["enum"] == ["excerpts", "overview"]
    assert schema["required"] == ["query"]
