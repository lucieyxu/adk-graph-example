"""App-boundary plugin that turns uploaded text files into stored documents.

Uploads arrive as ``inline_data`` parts on the user message. Left alone, every byte would be
written into session history and resent to the model on every turn. This plugin stores each
text upload once through :func:`~company_health_analyst.services.document_service.ingest_document`
and swaps the part for a ``[File: filename]`` token before the message is persisted.
"""

import logging

from google.adk.agents.context import Context
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

from company_health_analyst.services.document_service import ingest_document

logger = logging.getLogger(__name__)

TEXT_MIME_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
        "application/csv",
    }
)
"""Non-``text/*`` MIME types that are also ingested as plain text documents."""


def is_text_upload(part: types.Part) -> bool:
    """Returns True for inline uploads this plugin ingests (``text/*`` and common text types).

    Args:
        part: A part of the user message.

    Returns:
        True when the part carries inline data with a textual MIME type.
    """
    blob = part.inline_data
    if blob is None:
        return False
    mime_type = (blob.mime_type or "").split(";", 1)[0].strip().lower()
    return mime_type.startswith("text/") or mime_type in TEXT_MIME_TYPES


class DocumentIngestPlugin(BasePlugin):
    """Ingests text uploads as artifacts and replaces them with ``[File: ...]`` tokens.

    Each ``text/*`` (or JSON/XML/YAML/CSV) ``inline_data`` part is decoded as UTF-8, stored as
    an artifact, indexed as a ``DocumentEntry`` in ``state["documents"]``, and replaced by a
    ``[File: filename]`` text part. Non-text uploads (images, PDFs) are left untouched;
    undecodable text is replaced by a short ``[Upload Error: ...]`` notice instead of being
    kept as raw bytes. Uploads without a display name get ``upload_<invocation>_<index>.txt``.

    Why ``on_user_message_callback`` plus an explicit state event:

    * The runner calls ``on_user_message_callback`` *before* appending the user event and
      persists whatever ``Content`` it returns, so returning the token-only message is what
      keeps raw blobs out of stored history and out of every later model request.
    * The callback receives an ``InvocationContext``, not a context with tracked deltas, and
      the runner's own ``state_delta`` for the user event is not reachable from it. Writing
      to ``session.state`` directly would only change the in-memory copy, which database and
      Vertex AI session services never persist.
    * ADK's ``SaveFilesAsArtifactsPlugin`` defers its ``artifact_delta`` through a pending key
      in session state that a later ``before_agent_callback`` flushes. That leaks a plugin key
      into state and depends on an agent callback firing before anyone reads the documents.
    * Instead, ingestion runs against a ``Context`` built over the invocation, which records
      both the ``state_delta`` and the ``artifact_delta``, and the plugin appends them as one
      content-less ``user`` event through ``session_service.append_event``. This is the same
      mechanism the runner uses to persist a caller ``state_delta`` when resuming without a
      message. The entry is therefore stored before the user message event and before the
      coordinator's first model call.

    Register it on the ``App`` (``plugins=[DocumentIngestPlugin()]``) together with an
    artifact service; without one the plugin logs a warning and leaves messages unchanged.
    """

    def __init__(self, name: str = "document_ingest_plugin") -> None:
        """Initialises the plugin.

        Args:
            name: Plugin instance name.
        """
        super().__init__(name)

    async def on_user_message_callback(
        self,
        *,
        invocation_context: InvocationContext,
        user_message: types.Content,
    ) -> types.Content | None:
        """Ingests text uploads and returns the message with ``[File: ...]`` tokens.

        Args:
            invocation_context: The invocation the message starts.
            user_message: The incoming user message.

        Returns:
            The rewritten message, or None when there was nothing to ingest.
        """
        parts = user_message.parts or []
        if not any(is_text_upload(part) for part in parts):
            return None
        if invocation_context.artifact_service is None:
            logger.warning("No artifact service configured; uploads are kept inline.")
            return None

        ctx = Context(invocation_context)
        new_parts: list[types.Part] = []
        for index, part in enumerate(parts):
            if part.inline_data is None or not is_text_upload(part):
                new_parts.append(part)
                continue
            blob = part.inline_data
            filename = blob.display_name or f"upload_{invocation_context.invocation_id}_{index}.txt"
            try:
                text = (blob.data or b"").decode("utf-8-sig")
            except UnicodeDecodeError:
                logger.warning("Upload %r is not valid UTF-8; it was not ingested.", filename)
                new_parts.append(
                    types.Part.from_text(
                        text=(
                            f"[Upload Error: {filename} is not valid UTF-8 text and was not "
                            "read. Please save it as UTF-8 text or markdown and upload again.]"
                        )
                    )
                )
                continue
            new_parts.append(types.Part.from_text(text=await ingest_document(ctx, filename, text)))

        await self._persist(invocation_context, ctx.actions)
        return types.Content(role=user_message.role, parts=new_parts)

    async def _persist(self, invocation_context: InvocationContext, actions: EventActions) -> None:
        """Appends the recorded state and artifact deltas to the session as one event."""
        if not actions.state_delta and not actions.artifact_delta:
            return
        event = Event(
            invocation_id=invocation_context.invocation_id,
            author="user",
            actions=actions,
        )
        await invocation_context.session_service.append_event(
            session=invocation_context.session, event=event
        )
        logger.info(
            "Persisted %d ingested document(s) for invocation %s.",
            len(actions.artifact_delta),
            invocation_context.invocation_id,
        )
