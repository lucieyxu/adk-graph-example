"""Unit tests for ``DocumentIngestPlugin``.

The plugin is exercised both directly (``on_user_message_callback``) and through a real
``Runner`` with a scripted fake model, to prove the ``[File: ...]`` token replaces the raw
upload in persisted history and the ``DocumentEntry`` lands in persisted session state.
"""

import os
from collections.abc import AsyncGenerator

os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "1")
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "test-project")
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", "global")

from google.adk.agents import LlmAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.apps import App
from google.adk.artifacts import InMemoryArtifactService
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from company_health_analyst import state_keys
from company_health_analyst.plugins.document_ingest import DocumentIngestPlugin
from company_health_analyst.services.document_service import (
    MAX_DOCUMENT_CHARS,
    document_id_for,
)

APP_NAME = "company_health_analyst"
USER_ID = "user"
BRIEF_TEXT = "Account brief: review Acme Corp in the EMEA region for fiscal year 2025."


def _upload(
    data: bytes, mime_type: str = "text/markdown", display_name: str | None = "brief.md"
) -> types.Part:
    return types.Part(
        inline_data=types.Blob(data=data, mime_type=mime_type, display_name=display_name)
    )


def _message(*parts: types.Part) -> types.Content:
    return types.Content(role="user", parts=list(parts))


async def _invocation_context(
    artifact_service: InMemoryArtifactService | None = None,
) -> tuple[InvocationContext, InMemorySessionService]:
    session_service = InMemorySessionService()
    session = await session_service.create_session(app_name=APP_NAME, user_id=USER_ID)
    invocation_context = InvocationContext(
        session_service=session_service,
        artifact_service=artifact_service or InMemoryArtifactService(),
        invocation_id="inv-1",
        session=session,
    )
    return invocation_context, session_service


async def _persisted_state(
    session_service: InMemorySessionService, invocation_context: InvocationContext
) -> dict:
    session = await session_service.get_session(
        app_name=APP_NAME, user_id=USER_ID, session_id=invocation_context.session.id
    )
    assert session is not None
    return dict(session.state)


# --- on_user_message_callback -------------------------------------------------


async def test_text_upload_is_replaced_by_token_and_persisted() -> None:
    """A text upload becomes a [File: ...] token; artifact and state entry are persisted."""
    artifact_service = InMemoryArtifactService()
    invocation_context, session_service = await _invocation_context(artifact_service)
    plugin = DocumentIngestPlugin()

    result = await plugin.on_user_message_callback(
        invocation_context=invocation_context,
        user_message=_message(
            types.Part.from_text(text="Here is the brief."), _upload(BRIEF_TEXT.encode())
        ),
    )

    assert result is not None
    assert [part.text for part in result.parts or []] == ["Here is the brief.", "[File: brief.md]"]
    assert all(part.inline_data is None for part in result.parts or [])

    artifact = await artifact_service.load_artifact(
        app_name=APP_NAME,
        user_id=USER_ID,
        session_id=invocation_context.session.id,
        filename=document_id_for("brief.md"),
    )
    assert artifact is not None and artifact.text == BRIEF_TEXT

    state = await _persisted_state(session_service, invocation_context)
    (entry,) = state[state_keys.DOCUMENTS]
    assert entry["filename"] == "brief.md"
    assert entry["char_count"] == len(BRIEF_TEXT)
    assert entry["extracted"] is False


async def test_oversized_upload_is_truncated() -> None:
    """Oversized uploads are stored truncated and flagged."""
    invocation_context, session_service = await _invocation_context()

    await DocumentIngestPlugin().on_user_message_callback(
        invocation_context=invocation_context,
        user_message=_message(_upload(b"x" * (MAX_DOCUMENT_CHARS + 1), mime_type="text/plain")),
    )

    (entry,) = (await _persisted_state(session_service, invocation_context))[state_keys.DOCUMENTS]
    assert entry["truncated"] is True
    assert entry["char_count"] == MAX_DOCUMENT_CHARS


async def test_message_without_uploads_is_untouched() -> None:
    """Plain text turns pass through unchanged (None means 'no modification')."""
    invocation_context, session_service = await _invocation_context()

    result = await DocumentIngestPlugin().on_user_message_callback(
        invocation_context=invocation_context,
        user_message=_message(types.Part.from_text(text="hello")),
    )

    assert result is None
    assert state_keys.DOCUMENTS not in await _persisted_state(session_service, invocation_context)


async def test_unsupported_binary_upload_is_left_in_place() -> None:
    """Non-text uploads (images, PDFs) are not ingested as documents."""
    invocation_context, _ = await _invocation_context()
    image = _upload(b"\x89PNG\r\n", mime_type="image/png", display_name="logo.png")

    result = await DocumentIngestPlugin().on_user_message_callback(
        invocation_context=invocation_context, user_message=_message(image)
    )

    assert result is None


async def test_undecodable_text_upload_is_replaced_by_error_token() -> None:
    """A text upload that is not valid UTF-8 is dropped with a readable notice."""
    invocation_context, session_service = await _invocation_context()

    result = await DocumentIngestPlugin().on_user_message_callback(
        invocation_context=invocation_context,
        user_message=_message(_upload(b"\xff\xfe\x00bad", mime_type="text/plain")),
    )

    assert result is not None
    (part,) = result.parts or []
    assert part.inline_data is None
    assert part.text is not None and "brief.md" in part.text and "UTF-8" in part.text
    assert state_keys.DOCUMENTS not in await _persisted_state(session_service, invocation_context)


async def test_upload_without_display_name_gets_generated_filename() -> None:
    """Unnamed uploads get a deterministic per-invocation filename."""
    invocation_context, session_service = await _invocation_context()

    result = await DocumentIngestPlugin().on_user_message_callback(
        invocation_context=invocation_context,
        user_message=_message(_upload(BRIEF_TEXT.encode(), display_name=None)),
    )

    assert result is not None
    (part,) = result.parts or []
    assert part.text == "[File: upload_inv-1_0.txt]"
    (entry,) = (await _persisted_state(session_service, invocation_context))[state_keys.DOCUMENTS]
    assert entry["filename"] == "upload_inv-1_0.txt"


async def test_two_uploads_in_one_message() -> None:
    """Several uploads in one turn are all ingested, in order."""
    invocation_context, session_service = await _invocation_context()

    result = await DocumentIngestPlugin().on_user_message_callback(
        invocation_context=invocation_context,
        user_message=_message(
            _upload(b"first", display_name="a.md"),
            _upload(b"second", mime_type="application/json", display_name="b.json"),
        ),
    )

    assert result is not None
    assert [p.text for p in result.parts or []] == ["[File: a.md]", "[File: b.json]"]
    entries = (await _persisted_state(session_service, invocation_context))[state_keys.DOCUMENTS]
    assert [e["filename"] for e in entries] == ["a.md", "b.json"]


# --- Through the Runner -------------------------------------------------------


class RecordingLlm(BaseLlm):
    """Fake model that records each request and answers with fixed text."""

    requests: list[LlmRequest] = []

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.requests.append(llm_request)
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part.from_text(text="Got it.")])
        )


async def test_runner_persists_token_history_and_document_state() -> None:
    """End to end: history holds only the token, state holds the entry, model never sees bytes."""
    llm = RecordingLlm(model="fake-model", requests=[])
    agent = LlmAgent(name="coordinator", model=llm, instruction="Help the user.")
    session_service = InMemorySessionService()
    artifact_service = InMemoryArtifactService()
    runner = Runner(
        app=App(name=APP_NAME, root_agent=agent, plugins=[DocumentIngestPlugin()]),
        session_service=session_service,
        artifact_service=artifact_service,
    )
    session = await session_service.create_session(app_name=APP_NAME, user_id=USER_ID)

    async for _ in runner.run_async(
        user_id=USER_ID,
        session_id=session.id,
        new_message=_message(
            types.Part.from_text(text="Brief attached."), _upload(BRIEF_TEXT.encode())
        ),
    ):
        pass

    stored = await session_service.get_session(
        app_name=APP_NAME, user_id=USER_ID, session_id=session.id
    )
    assert stored is not None
    (entry,) = stored.state[state_keys.DOCUMENTS]
    assert entry["doc_id"] == document_id_for("brief.md")

    user_parts = [
        part
        for event in stored.events
        if event.author == "user" and event.content
        for part in event.content.parts or []
    ]
    assert [part.text for part in user_parts] == ["Brief attached.", "[File: brief.md]"]
    assert all(part.inline_data is None for part in user_parts)
    doc_id = document_id_for("brief.md")
    assert any(doc_id in (e.actions.artifact_delta or {}) for e in stored.events)

    (request,) = llm.requests
    sent = [part for content in request.contents for part in content.parts or []]
    assert any(part.text == "[File: brief.md]" for part in sent)
    assert all(part.inline_data is None for part in sent)

    artifact = await artifact_service.load_artifact(
        app_name=APP_NAME,
        user_id=USER_ID,
        session_id=session.id,
        filename=entry["doc_id"],
    )
    assert artifact is not None and artifact.text == BRIEF_TEXT
