"""App-boundary safety plugin: default safety settings plus a pluggable moderation hook."""

import hashlib
import logging
from dataclasses import dataclass
from typing import Protocol

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

logger = logging.getLogger(__name__)

DEFAULT_SAFETY_SETTINGS: tuple[types.SafetySetting, ...] = tuple(
    types.SafetySetting(
        category=category, threshold=types.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE
    )
    for category in (
        types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
        types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
    )
)
"""Applied to every model call whose config does not already set ``safety_settings``."""

REFUSAL_MESSAGE = (
    "I can't help with that request. I can analyse a company's health, answer questions "
    "about an uploaded brief, or compare previous reports."
)
"""Model-role reply returned instead of calling the model when moderation flags a turn."""

TEMP_SCREENED_TURN_SHA = "temp:safety_screened_turn_sha256"
"""Invocation-scoped digest of the latest user turn that already passed moderation.

Private to this plugin. It lets later tool rounds of the same turn skip re-screening, and
``temp:`` keeps it out of the persisted session.
"""


@dataclass(frozen=True, slots=True)
class ModerationVerdict:
    """Outcome of screening one user turn.

    Attributes:
        flagged: Whether the text must not be sent to the model.
        reason: Optional machine-readable reason, logged but never shown to the user.
    """

    flagged: bool
    reason: str | None = None


class ModerationValidator(Protocol):
    """Extension point for an external moderation service (e.g. Model Armor).

    Implementations receive only the text of the user message that started the current
    invocation (the latest user turn), never prior turns, tool results, specialist
    payloads, or the coordinator's dynamic ``<brief_status>`` instruction.
    """

    async def screen(self, text: str) -> ModerationVerdict:
        """Screens one user turn.

        Args:
            text: Text of the latest user message.

        Returns:
            The moderation verdict.
        """
        ...


def _turn_text(content: types.Content | None) -> str | None:
    """Joins the text parts of a user turn, or returns ``None`` if it has no text."""
    texts = [part.text for part in (content.parts or []) if part.text] if content else []
    return "\n".join(texts) or None


def _refusal() -> LlmResponse:
    """Builds the safe, tool-free reply used when a turn is blocked."""
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part.from_text(text=REFUSAL_MESSAGE)])
    )


class SafetyGuardrailPlugin(BasePlugin):
    """Injects default safety settings and optionally screens the latest user turn.

    ``before_model_callback`` runs for every model call in the app (coordinator and
    specialists). It fills in ``DEFAULT_SAFETY_SETTINGS`` when a request has none, so
    per-agent configs that set their own settings win. When a ``ModerationValidator`` is
    configured, the latest user turn (``callback_context.user_content``, the message
    that started the invocation) is screened once per invocation; a flagged turn
    short-circuits the model call with ``REFUSAL_MESSAGE``. Reading the invocation's user
    content rather than ``llm_request.contents`` keeps prior turns, tool results and
    specialist payloads (document text sent to extractors) out of moderation. Turns
    without text, such as confirmation-card responses, are not screened.

    Attributes:
        validator: Optional moderation hook.
        block_on_validator_error: Refuse (fail closed) instead of continuing (fail open)
            when the validator itself raises.
    """

    def __init__(
        self,
        validator: ModerationValidator | None = None,
        *,
        block_on_validator_error: bool = False,
        name: str = "safety_guardrail_plugin",
    ) -> None:
        """Initialises the plugin.

        Args:
            validator: Optional moderation hook screening the latest user turn.
            block_on_validator_error: Fail closed when the validator raises.
            name: Unique plugin name within the app.
        """
        super().__init__(name=name)
        self.validator = validator
        self.block_on_validator_error = block_on_validator_error

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        """Applies safety settings and moderation before a model call.

        Args:
            callback_context: The callback context for this model call.
            llm_request: The request about to be sent, modified in place.

        Returns:
            A refusal ``LlmResponse`` when the latest user turn is blocked, else ``None``.
        """
        if not llm_request.config.safety_settings:
            llm_request.config.safety_settings = [
                setting.model_copy() for setting in DEFAULT_SAFETY_SETTINGS
            ]
        if self.validator is None:
            return None
        text = _turn_text(callback_context.user_content)
        if text is None:
            return None
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if callback_context.state.get(TEMP_SCREENED_TURN_SHA) == digest:
            return None
        try:
            verdict = await self.validator.screen(text)
        except Exception:
            logger.exception(
                "Moderation validator failed (invocation %s); %s.",
                callback_context.invocation_id,
                "blocking turn" if self.block_on_validator_error else "allowing turn",
            )
            return _refusal() if self.block_on_validator_error else None
        if verdict.flagged:
            logger.warning(
                "Moderation flagged the latest user turn (invocation %s, reason %s).",
                callback_context.invocation_id,
                verdict.reason,
            )
            return _refusal()
        callback_context.state[TEMP_SCREENED_TURN_SHA] = digest
        return None
