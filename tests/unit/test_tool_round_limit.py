"""Tests for the ``ToolRoundLimit`` before-model callback."""

from typing import Any
from unittest.mock import MagicMock

import pytest
from google.adk.agents.callback_context import CallbackContext
from google.adk.flows.llm_flows.prompt._instructions import _label_dynamic_instruction
from google.adk.models.llm_request import LlmRequest
from google.adk.tools.base_tool import BaseTool
from google.genai import types

from company_health_analyst.plugins.tool_round_limit import (
    ANSWER_NOW_INSTRUCTION,
    DYNAMIC_INSTRUCTION_MARKER,
    ToolRoundLimit,
    count_tool_rounds,
    latest_user_message_index,
    latest_user_text,
)


def _user(text: str) -> types.Content:
    return types.Content(role="user", parts=[types.Part.from_text(text=text)])


def _status() -> types.Content:
    """Dynamic instruction exactly as ADK 2.15 carries it when static_instruction is set."""
    return _user(_label_dynamic_instruction('<brief_status stage="ready" next_action="x">'))


def _round(name: str = "search_brief_documents", parallel: int = 1) -> list[types.Content]:
    """One tool round: a model turn with function call(s) and the matching responses."""
    calls = [
        types.Part.from_function_call(name=name, args={"query": str(i)}) for i in range(parallel)
    ]
    responses = [
        types.Part.from_function_response(name=name, response={"ok": i}) for i in range(parallel)
    ]
    return [
        types.Content(role="model", parts=calls),
        types.Content(role="user", parts=responses),
    ]


def _rounds(n: int) -> list[types.Content]:
    contents: list[types.Content] = []
    for _ in range(n):
        contents += _round()
    return contents


def _request(contents: list[types.Content]) -> LlmRequest:
    request = LlmRequest(contents=contents)
    request.config.tools = [
        types.Tool(function_declarations=[types.FunctionDeclaration(name="search_brief_documents")])
    ]
    request.config.tool_config = types.ToolConfig(
        function_calling_config=types.FunctionCallingConfig(
            mode=types.FunctionCallingConfigMode.ANY
        )
    )
    request.tools_dict["search_brief_documents"] = MagicMock(spec=BaseTool)
    return request


async def _invoke(limit: ToolRoundLimit, request: LlmRequest) -> Any:
    ctx = MagicMock(spec=CallbackContext)
    ctx.invocation_id = "inv-1"
    return await limit(callback_context=ctx, llm_request=request)


def _withdrawn(request: LlmRequest) -> bool:
    instructions = str(request.config.system_instruction or "")
    return (
        not request.config.tools
        and request.config.tool_config is None
        and not request.tools_dict
        and ANSWER_NOW_INSTRUCTION in instructions
    )


def test_marker_matches_adk_dynamic_instruction_fence() -> None:
    from google.adk.flows.llm_flows.prompt._instructions import _INSTRUCTION_BEGIN

    assert DYNAMIC_INSTRUCTION_MARKER == _INSTRUCTION_BEGIN


def test_rejects_non_positive_limit() -> None:
    with pytest.raises(ValueError):
        ToolRoundLimit(max_rounds=0)


def test_counts_rounds_since_latest_user_message() -> None:
    contents = [_user("hi"), *_rounds(2), _user("now about Acme Corp"), *_rounds(3)]
    assert count_tool_rounds(contents) == 3
    assert latest_user_message_index(contents) == 5
    assert latest_user_text(contents) == "now about Acme Corp"


def test_parallel_calls_in_one_model_turn_count_as_one_round() -> None:
    assert count_tool_rounds([_user("go"), *_round(parallel=3), *_round()]) == 2


def test_dynamic_instruction_frames_are_not_user_turns() -> None:
    """ADK inserts the status block after the last function response on every round."""
    contents = [_user("go"), *_rounds(2), _status(), *_round(), _status()]
    assert count_tool_rounds(contents) == 3
    assert latest_user_text(contents) == "go"


def test_static_prefix_placement_at_index_zero_is_ignored() -> None:
    contents = [_status(), _user("go"), *_rounds(4)]
    assert count_tool_rounds(contents) == 4


def test_no_user_message_counts_all_rounds() -> None:
    assert latest_user_message_index(_rounds(2)) is None
    assert latest_user_text(_rounds(2)) is None
    assert count_tool_rounds(_rounds(2)) == 2


async def test_under_limit_leaves_request_untouched() -> None:
    request = _request([_user("go"), *_rounds(4), _status()])
    assert await _invoke(ToolRoundLimit(max_rounds=5), request) is None
    assert request.config.tools
    assert request.tools_dict
    assert request.config.system_instruction is None


async def test_runaway_loop_is_stopped_at_max_rounds() -> None:
    request = _request([_user("go"), *_rounds(5), _status()])
    assert await _invoke(ToolRoundLimit(max_rounds=5), request) is None
    assert _withdrawn(request)


async def test_answer_now_is_appended_after_existing_system_instruction() -> None:
    request = _request([_user("go"), *_rounds(2)])
    request.config.system_instruction = "STATIC POLICY"
    await _invoke(ToolRoundLimit(max_rounds=2), request)
    instructions = str(request.config.system_instruction)
    assert instructions.startswith("STATIC POLICY")
    assert instructions.endswith(ANSWER_NOW_INSTRUCTION)


async def test_resets_cleanly_on_next_user_turn() -> None:
    limit = ToolRoundLimit(max_rounds=2)
    first = _request([_user("go"), *_rounds(2)])
    await _invoke(limit, first)
    assert _withdrawn(first)

    history = [_user("go"), *_rounds(2), types.Content(role="model", parts=[types.Part(text="ok")])]
    second = _request([*history, _user("and the region?"), _status()])
    assert await _invoke(limit, second) is None
    assert second.config.tools
    assert second.tools_dict


async def test_limit_is_stateless_across_concurrent_sessions() -> None:
    limit = ToolRoundLimit(max_rounds=2)
    busy = _request([_user("a"), *_rounds(2)])
    fresh = _request([_user("b")])
    await _invoke(limit, busy)
    assert await _invoke(limit, fresh) is None
    assert fresh.config.tools
