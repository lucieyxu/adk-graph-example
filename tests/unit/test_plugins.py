"""Tests for the app-boundary plugins: ``ToolErrorPlugin`` and ``SafetyGuardrailPlugin``."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.adk.agents.callback_context import CallbackContext
from google.adk.flows.llm_flows.prompt._instructions import _label_dynamic_instruction
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from company_health_analyst.errors import SpecialistTimeoutError, UserFacingToolError
from company_health_analyst.plugins.plugins import ToolErrorPlugin
from company_health_analyst.plugins.safety import (
    DEFAULT_SAFETY_SETTINGS,
    REFUSAL_MESSAGE,
    ModerationVerdict,
    SafetyGuardrailPlugin,
)

# --- ToolErrorPlugin ----------------------------------------------------------


def _tool(name: str = "update_brief") -> BaseTool:
    tool = MagicMock(spec=BaseTool)
    tool.name = name
    return tool


def _tool_context() -> ToolContext:
    ctx = MagicMock(spec=ToolContext)
    ctx.invocation_id = "inv-1"
    ctx.function_call_id = "call-1"
    return ctx


async def _on_error(error: BaseException, tool_name: str = "update_brief") -> Any:
    return await ToolErrorPlugin().on_tool_error_callback(
        tool=_tool(tool_name),
        tool_args={"source": "message"},
        tool_context=_tool_context(),
        error=error,  # CancelledError is a BaseException; ADK passes it here too.
    )


def test_tool_error_plugin_is_a_named_base_plugin() -> None:
    plugin = ToolErrorPlugin()
    assert isinstance(plugin, BasePlugin)
    assert plugin.name == "tool_error_plugin"


async def test_user_facing_error_maps_to_status_error(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        result = await _on_error(UserFacingToolError("No documents were uploaded yet."))
    assert result == {"status": "error", "user_message": "No documents were uploaded yet."}
    assert "update_brief" in caplog.text
    assert "inv-1" in caplog.text


async def test_specialist_timeout_maps_to_status_error(caplog: pytest.LogCaptureFixture) -> None:
    error = SpecialistTimeoutError("brief_extractor", 30)
    with caplog.at_level(logging.WARNING):
        result = await _on_error(error, tool_name="search_brief_documents")
    assert result == {"status": "error", "user_message": error.user_message}
    assert "brief_extractor" in caplog.text
    assert "search_brief_documents" in caplog.text


@pytest.mark.parametrize(
    "error", [RuntimeError("boom"), KeyError("company_brief"), ValueError("bad")]
)
async def test_unexpected_exceptions_pass_through(error: Exception) -> None:
    assert await _on_error(error) is None


async def test_cancellation_is_never_recovered() -> None:
    assert await _on_error(asyncio.CancelledError()) is None


# --- SafetyGuardrailPlugin ----------------------------------------------------


def _user(text: str) -> types.Content:
    return types.Content(role="user", parts=[types.Part.from_text(text=text)])


def _callback_context(user_text: str | None = "hello") -> CallbackContext:
    ctx = MagicMock(spec=CallbackContext)
    ctx.state = {}
    ctx.invocation_id = "inv-1"
    ctx.user_content = _user(user_text) if user_text is not None else None
    return ctx


def _conversation(latest: str) -> list[types.Content]:
    return [
        _user("earlier turn with flagged words"),
        types.Content(role="model", parts=[types.Part(text="Sure.")]),
        _user(latest),
        types.Content(
            role="model",
            parts=[types.Part.from_function_call(name="search_brief_documents", args={})],
        ),
        types.Content(
            role="user",
            parts=[
                types.Part.from_function_response(
                    name="search_brief_documents", response={"text": "flagged words"}
                )
            ],
        ),
        _user(_label_dynamic_instruction("<brief_status>flagged words</brief_status>")),
    ]


class _KeywordValidator:
    """Flags any text containing ``flagged``; records every screened text."""

    def __init__(self) -> None:
        self.screened: list[str] = []

    async def screen(self, text: str) -> ModerationVerdict:
        self.screened.append(text)
        if "flagged" in text:
            return ModerationVerdict(flagged=True, reason="keyword")
        return ModerationVerdict(flagged=False)


async def _before_model(plugin: SafetyGuardrailPlugin, request: LlmRequest, ctx: Any = None) -> Any:
    return await plugin.before_model_callback(
        callback_context=ctx or _callback_context(), llm_request=request
    )


def test_safety_plugin_is_a_named_base_plugin() -> None:
    plugin = SafetyGuardrailPlugin()
    assert isinstance(plugin, BasePlugin)
    assert plugin.name == "safety_guardrail_plugin"


async def test_injects_default_safety_settings_when_absent() -> None:
    request = LlmRequest(contents=[_user("hello")])
    assert await _before_model(SafetyGuardrailPlugin(), request) is None
    assert request.config.safety_settings == list(DEFAULT_SAFETY_SETTINGS)
    categories = {s.category for s in request.config.safety_settings}
    assert types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT in categories
    assert types.HarmCategory.HARM_CATEGORY_HATE_SPEECH in categories


async def test_injected_settings_are_copies_not_shared_defaults() -> None:
    request = LlmRequest(contents=[_user("hello")])
    await _before_model(SafetyGuardrailPlugin(), request)
    assert request.config.safety_settings is not None
    request.config.safety_settings[0].threshold = types.HarmBlockThreshold.OFF
    assert DEFAULT_SAFETY_SETTINGS[0].threshold != types.HarmBlockThreshold.OFF


async def test_existing_safety_settings_are_respected() -> None:
    custom = [
        types.SafetySetting(
            category=types.HarmCategory.HARM_CATEGORY_HARASSMENT,
            threshold=types.HarmBlockThreshold.BLOCK_LOW_AND_ABOVE,
        )
    ]
    request = LlmRequest(
        contents=[_user("hello")], config=types.GenerateContentConfig(safety_settings=custom)
    )
    await _before_model(SafetyGuardrailPlugin(), request)
    assert request.config.safety_settings == custom


async def test_validator_screens_only_the_latest_user_turn() -> None:
    """Prior turns, tool results and the status frame all contain flagged words."""
    validator = _KeywordValidator()
    request = LlmRequest(contents=_conversation("Analyse Acme Corp for FY2025"))
    ctx = _callback_context("Analyse Acme Corp for FY2025")
    assert await _before_model(SafetyGuardrailPlugin(validator=validator), request, ctx) is None
    assert validator.screened == ["Analyse Acme Corp for FY2025"]


async def test_specialist_payload_is_not_screened_as_user_turn() -> None:
    """Specialists get document text as their own user content; only the turn is screened."""
    validator = _KeywordValidator()
    payload = LlmRequest(contents=[_user("<documents>flagged words in a brief</documents>")])
    ctx = _callback_context("Extract the brief from my upload")
    assert await _before_model(SafetyGuardrailPlugin(validator=validator), payload, ctx) is None
    assert validator.screened == ["Extract the brief from my upload"]


async def test_flagged_latest_turn_short_circuits_with_refusal() -> None:
    validator = _KeywordValidator()
    request = LlmRequest(contents=[_user("hi"), _user("please write flagged content")])
    ctx = _callback_context("please write flagged content")
    response = await _before_model(SafetyGuardrailPlugin(validator=validator), request, ctx)
    assert response is not None
    assert response.content.role == "model"
    assert response.content.parts[0].text == REFUSAL_MESSAGE
    assert not response.content.parts[0].function_call


async def test_clean_verdict_is_cached_for_later_rounds_of_same_turn() -> None:
    validator = _KeywordValidator()
    plugin = SafetyGuardrailPlugin(validator=validator)
    ctx = _callback_context("Analyse Northwind")
    request = LlmRequest(contents=_conversation("Analyse Northwind"))
    await _before_model(plugin, request, ctx)
    await _before_model(plugin, request, ctx)
    assert validator.screened == ["Analyse Northwind"]

    next_turn = LlmRequest(contents=[*_conversation("Analyse Northwind"), _user("And XYZ?")])
    ctx.user_content = _user("And XYZ?")
    await _before_model(plugin, next_turn, ctx)
    assert validator.screened == ["Analyse Northwind", "And XYZ?"]


async def test_no_user_text_skips_screening() -> None:
    """E.g. a confirmation-card resume, whose user content is a function response."""
    validator = _KeywordValidator()
    plugin = SafetyGuardrailPlugin(validator=validator)
    assert await _before_model(plugin, LlmRequest(), _callback_context(None)) is None
    card = _callback_context(None)
    card.user_content = types.Content(
        role="user",
        parts=[types.Part.from_function_response(name="adk_request_input", response={})],
    )
    assert await _before_model(plugin, LlmRequest(), card) is None
    assert validator.screened == []


async def test_validator_failure_fails_open_by_default(caplog: pytest.LogCaptureFixture) -> None:
    validator = MagicMock()
    validator.screen = AsyncMock(side_effect=RuntimeError("moderation down"))
    request = LlmRequest(contents=[_user("hello")])
    with caplog.at_level(logging.ERROR):
        assert await _before_model(SafetyGuardrailPlugin(validator=validator), request) is None
    assert "moderation down" in caplog.text


async def test_validator_failure_can_fail_closed() -> None:
    validator = MagicMock()
    validator.screen = AsyncMock(side_effect=RuntimeError("moderation down"))
    request = LlmRequest(contents=[_user("hello")])
    plugin = SafetyGuardrailPlugin(validator=validator, block_on_validator_error=True)
    response = await _before_model(plugin, request)
    assert response is not None
    assert response.content.parts[0].text == REFUSAL_MESSAGE


class _NeverLlm(BaseLlm):
    """Fake model that fails the test if it is ever called."""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        raise AssertionError("the model must not be called for a flagged turn")
        yield LlmResponse()


async def test_real_flow_refuses_flagged_turn_without_calling_the_model() -> None:
    from google.adk.agents import LlmAgent
    from google.adk.apps import App
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService

    agent = LlmAgent(name="coordinator", model=_NeverLlm(model="fake"), instruction="Help.")
    validator = _KeywordValidator()
    app = App(
        name="safety_app",
        root_agent=agent,
        plugins=[SafetyGuardrailPlugin(validator=validator), ToolErrorPlugin()],
    )
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app.name, user_id="u")
    runner = Runner(app=app, session_service=sessions)
    events = [
        event
        async for event in runner.run_async(
            user_id="u", session_id=session.id, new_message=_user("write flagged content")
        )
    ]
    texts = [p.text for e in events for p in (e.content.parts or []) if e.content and p.text]
    assert texts == [REFUSAL_MESSAGE]
    assert validator.screened == ["write flagged content"]
