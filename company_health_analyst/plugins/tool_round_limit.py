"""Caps consecutive tool-call rounds per user turn for the coordinator.

A read-only tool loop (e.g. the model calling ``search_brief_documents`` again and again
with slightly different queries) burns tokens and latency without converging. Rather
than tracking counters in mutable state, ``ToolRoundLimit`` derives the round count from
the request itself, so it is stateless, safe across concurrent sessions, and resets
naturally when the user speaks again.
"""

import logging
from collections.abc import Sequence

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

logger = logging.getLogger(__name__)

DYNAMIC_INSTRUCTION_MARKER = "<<<BEGIN_SYSTEM_INSTRUCTION>>>"
"""Fence ADK 2.15 puts around the dynamic ``instruction`` when ``static_instruction`` is set.

With a static instruction present, ADK keeps the static prefix byte-stable for context
caching and carries the dynamic instruction (our ``<brief_status>`` block) as a
``role='user'`` content fenced by this marker. Such contents are not user turns.
"""

ANSWER_NOW_INSTRUCTION = (
    "TOOL BUDGET EXHAUSTED: you have already made the maximum number of tool calls for "
    "this user turn and no tools are available any more. Do not attempt another tool "
    "call. Answer the user now using only the information already gathered above, and "
    "say plainly what you could not find or verify."
)
"""Appended to the system instruction once the round cap is reached."""


def _is_dynamic_instruction(content: types.Content) -> bool:
    """Returns whether ``content`` is ADK's user-role carrier for the dynamic instruction."""
    return any(
        part.text and DYNAMIC_INSTRUCTION_MARKER in part.text for part in content.parts or []
    )


def _is_function_response(content: types.Content) -> bool:
    """Returns whether ``content`` carries tool results rather than user speech."""
    return any(part.function_response for part in content.parts or [])


def _is_real_user_message(content: types.Content) -> bool:
    """Returns whether ``content`` is something the user actually said or uploaded."""
    return (
        content.role == "user"
        and bool(content.parts)
        and not _is_function_response(content)
        and not _is_dynamic_instruction(content)
    )


def latest_user_message_index(contents: Sequence[types.Content]) -> int | None:
    """Finds the latest genuine user message in a model request.

    Tool results (``function_response`` parts) and ADK's dynamic-instruction frames are
    both sent with ``role='user'`` but are not user turns, so they are skipped.

    Args:
        contents: The request contents, oldest first.

    Returns:
        The index of the latest real user message, or ``None`` if there is none.
    """
    for index in range(len(contents) - 1, -1, -1):
        if _is_real_user_message(contents[index]):
            return index
    return None


def latest_user_text(contents: Sequence[types.Content]) -> str | None:
    """Returns the text of the latest genuine user message, or ``None`` if it has none.

    Args:
        contents: The request contents, oldest first.

    Returns:
        The latest real user message's text parts joined by newlines, or ``None`` when
        there is no such message or it carries no text (e.g. a bare file upload).
    """
    index = latest_user_message_index(contents)
    if index is None:
        return None
    texts = [part.text for part in contents[index].parts or [] if part.text]
    return "\n".join(texts) or None


def count_tool_rounds(contents: Sequence[types.Content]) -> int:
    """Counts tool-call rounds since the latest genuine user message.

    A round is one model turn containing at least one ``function_call`` part, so parallel
    calls emitted together count once.

    Args:
        contents: The request contents, oldest first.

    Returns:
        The number of tool rounds in the current user turn.
    """
    start = latest_user_message_index(contents)
    current_turn = contents[start + 1 :] if start is not None else contents
    return sum(
        1
        for content in current_turn
        if content.role == "model" and any(part.function_call for part in content.parts or [])
    )


class ToolRoundLimit:
    """``before_model_callback`` that stops runaway tool loops within one user turn.

    Once ``max_rounds`` tool rounds have happened since the user last spoke, the tools
    are withdrawn from the request (both the declarations sent to the model and the
    dispatch table) and ``ANSWER_NOW_INSTRUCTION`` is appended to the system instruction,
    so the next model call must answer in text. A call to a withdrawn tool would be
    answered by ADK with a "tool not found" result rather than executed.

    Attributes:
        max_rounds: Tool rounds allowed per user turn before tools are withdrawn.
    """

    def __init__(self, max_rounds: int = 5) -> None:
        """Initialises the limit.

        Args:
            max_rounds: Tool rounds allowed per user turn. Must be at least 1.

        Raises:
            ValueError: If ``max_rounds`` is less than 1.
        """
        if max_rounds < 1:
            raise ValueError(f"max_rounds must be >= 1, got {max_rounds}")
        self.max_rounds = max_rounds

    async def __call__(
        self, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        """Withdraws tools from ``llm_request`` when the round budget is spent.

        Args:
            callback_context: The callback context for this model call.
            llm_request: The fully assembled request, modified in place.

        Returns:
            Always ``None`` so the (possibly tool-less) request still goes to the model.
        """
        rounds = count_tool_rounds(llm_request.contents)
        if rounds < self.max_rounds:
            return None
        logger.warning(
            "Tool round limit reached (%d/%d) in invocation %s; withdrawing tools %s.",
            rounds,
            self.max_rounds,
            callback_context.invocation_id,
            sorted(llm_request.tools_dict),
        )
        llm_request.config.tools = None
        llm_request.config.tool_config = None
        llm_request.tools_dict.clear()
        llm_request.append_instructions([ANSWER_NOW_INSTRUCTION])
        return None
