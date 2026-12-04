import asyncio
import logging
from typing import Any, Literal

import httpx
from google.adk.agents.context import Context
from google.adk.tools.tool_context import ToolContext
from google.genai import errors as genai_errors
from pydantic import ValidationError

from company_health_analyst import state_keys
from company_health_analyst.errors import SpecialistTimeoutError, UserFacingToolError
from company_health_analyst.schemas import DocumentEntry
from company_health_analyst.services import document_service

logger = logging.getLogger(__name__)

DOCUMENT_SEARCH_TIMEOUT_S = 90.0
"""Wall-clock budget for one ``search_brief_documents`` call, including model retries."""

_DOCUMENT_READER_UNAVAILABLE = (
    "The document reader is temporarily unavailable. Please try again in a moment."
)


def fetch_report_context(ctx: Context) -> dict[str, Any]:
    """Retrieves active company brief, searches, and synthesized report from session context.

    Use this tool whenever the user asks about what has been analyzed, what search facts
    were gathered, or needs a summary of the current report.
    """
    default_msg = "No report has been synthesized yet. The user needs to confirm the brief first."
    return {
        "company_brief": ctx.state.get("company_brief", {}),
        "search_results": ctx.state.get("search_results", {}),
        "report_markdown": ctx.state.get("report_markdown", default_msg),
    }


def search_previous_reports(ctx: Context, query: str) -> list[str]:
    """Searches the mock historical archives for previous company health analyses.

    Use this tool to compare current performance against previous timeframe metrics.

    Args:
        query: The name of the company or topic to search for in archives.
    """
    query_lower = query.lower()
    if "xyz" in query_lower:
        return [
            (
                "Archive: 2024 XYZ Europe Health Report. Overall Rating: Strong Growth. "
                "Major Risk: Tech Regulations. Core Margin: 24%."
            ),
            (
                "Archive: 2023 XYZ Global Health Report. Overall Rating: Outperforming. "
                "Margin: 22.5%."
            ),
        ]

    return [f"Archive Search: No historical reports found for query '{query}'."]


async def search_brief_documents(
    query: str,
    tool_context: ToolContext,
    filename: str | None = None,
    mode: Literal["excerpts", "overview"] = "excerpts",
) -> dict[str, Any]:
    """Reads the documents the user uploaded in this session and returns verbatim evidence.

    Uploaded files appear in the conversation only as `[File: filename]` tokens; their text
    is stored separately and this tool is the ONLY way to see what they say. Use it to
    answer questions about an uploaded file, to check what a document says before telling
    the user, or to give an overview of what was shared. This tool is read-only: it never
    changes the company brief (use the brief update workflow for that).

    Modes:
    - "excerpts" (default): finds passages relevant to `query`. Every returned quote has
      been verified to appear word for word in the document, so you may quote it to the
      user as-is. Prefer this for specific questions ("Which region does the brief cover?",
      "What time period is requested?").
    - "overview": returns a short summary of each document (cached after the first call,
      so repeating it is cheap). Use it when the user asks what a file is about or what was
      uploaded. `query` is ignored in this mode; pass an empty string.

    If the result contains "note", some proposed passages could not be verified and were
    removed: tell the user the documents do not clearly state the rest rather than guessing.
    If the result contains "error", relay its guidance to the user instead of retrying with
    the same arguments; an unknown filename error lists the valid filenames.

    Args:
        query: What to look for, in plain language. Required for "excerpts"; use "" for
            "overview".
        filename: Exact name of one uploaded file to read (as shown in its `[File: ...]`
            token). Omit to read all uploaded files.
        mode: "excerpts" for verified passages answering `query`, or "overview" for a
            per-document summary.

    Returns:
        For "excerpts": {"mode": "excerpts", "passages": [{"filename", "quote"}, ...]} plus
        "note" when unverified passages were removed, or "message" when nothing matched.
        For "overview": {"mode": "overview", "overviews": {filename: overview}}.
        On failure: {"error": "<plain-language explanation and next step>"}.
    """
    try:
        async with asyncio.timeout(DOCUMENT_SEARCH_TIMEOUT_S):
            if mode == "overview":
                return await _document_overviews(tool_context, filename)
            if mode == "excerpts":
                return await _document_excerpts(tool_context, query, filename)
            raise UserFacingToolError("mode must be either 'excerpts' or 'overview'.")
    except TimeoutError:
        logger.warning(
            "search_brief_documents timed out after %.0fs (mode=%s, filename=%r).",
            DOCUMENT_SEARCH_TIMEOUT_S,
            mode,
            filename,
        )
        timeout = SpecialistTimeoutError("document search", DOCUMENT_SEARCH_TIMEOUT_S)
        return {"error": timeout.user_message}
    except UserFacingToolError as exc:
        return {"error": exc.user_message}
    except (genai_errors.APIError, httpx.TransportError, ValidationError) as exc:
        logger.warning(
            "search_brief_documents model call failed (mode=%s, filename=%r): %s",
            mode,
            filename,
            type(exc).__name__,
        )
        return {"error": _DOCUMENT_READER_UNAVAILABLE}


def _strip_file_token(filename: str) -> str:
    """Accepts both ``brief.md`` and the chat token form ``[File: brief.md]``."""
    name = filename.strip()
    if name.startswith("[File:") and name.endswith("]"):
        return name[len("[File:") : -1].strip()
    return name


def _select_documents(ctx: Context, filename: str | None) -> list[DocumentEntry]:
    """Returns the indexed documents to read, or raises a recoverable error."""
    entries = document_service.list_documents(ctx)
    if not entries:
        raise UserFacingToolError(
            "No documents have been uploaded in this session yet. Ask the user to upload the "
            "brief as a text or markdown file."
        )
    if not filename:
        return entries

    wanted = _strip_file_token(filename)
    matches = [entry for entry in entries if entry.filename == wanted]
    if not matches:
        available = ", ".join(entry.filename for entry in entries)
        raise UserFacingToolError(
            f"No uploaded document is named '{wanted}'. Available files: {available}. "
            "Call again with one of these filenames, or omit filename to read all of them."
        )
    return matches


async def _load_texts(ctx: Context, entries: list[DocumentEntry]) -> dict[str, str]:
    """Loads document texts from the artifact service, keyed by filename."""
    texts = await asyncio.gather(
        *(document_service.load_document_text(ctx, entry) for entry in entries)
    )
    loaded: dict[str, str] = {}
    for entry, text in zip(entries, texts, strict=True):
        if text is None:
            raise UserFacingToolError(
                f"The stored text for '{entry.filename}' could not be found. Ask the user to "
                "upload it again."
            )
        loaded[entry.filename] = text
    return loaded


async def _document_excerpts(ctx: Context, query: str, filename: str | None) -> dict[str, Any]:
    """Implements ``mode="excerpts"``: verified passages answering ``query``."""
    if not query.strip():
        raise UserFacingToolError(
            "Provide a query describing what to look for, or use mode='overview' for a "
            "summary of the uploaded documents."
        )
    entries = _select_documents(ctx, filename)
    documents = await _load_texts(ctx, entries)
    found = await document_service.quote_passages(query, documents)

    result: dict[str, Any] = {
        "mode": "excerpts",
        "passages": [passage.model_dump() for passage in found.passages],
    }
    if found.note:
        result["note"] = found.note
    if not found.passages:
        result["message"] = "No passage in the documents matched the query verbatim."
    return result


async def _document_overviews(ctx: Context, filename: str | None) -> dict[str, Any]:
    """Implements ``mode="overview"``: cached per-document summaries."""
    entries = _select_documents(ctx, filename)
    cache: dict[str, str] = dict(ctx.state.get(state_keys.DOCUMENT_OVERVIEWS) or {})
    missing = [entry for entry in entries if entry.filename not in cache]
    if missing:
        documents = await _load_texts(ctx, missing)
        cache.update(await document_service.summarise_documents(documents))
        ctx.state[state_keys.DOCUMENT_OVERVIEWS] = cache
    return {
        "mode": "overview",
        "overviews": {entry.filename: cache[entry.filename] for entry in entries},
    }
