"""App-boundary plugin that turns expected tool failures into recoverable tool results."""

import logging
from typing import Any

from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

from company_health_analyst.errors import SpecialistTimeoutError, UserFacingToolError

logger = logging.getLogger(__name__)

ERROR_STATUS = "error"


class ToolErrorPlugin(BasePlugin):
    """Maps expected, user-facing tool errors to ``{"status": "error", "user_message": ...}``.

    Root tools (``search_brief_documents``, ``update_brief``,
    ``run_company_health_analysis``) raise ``UserFacingToolError`` (or its subclass
    ``SpecialistTimeoutError``) for failures the user can act on. Returning a structured
    result lets the coordinator relay a helpful recovery message instead of the
    invocation crashing or a stack trace leaking into the model prompt. Every other
    exception is unexpected and is passed through untouched so it surfaces as a bug.
    """

    def __init__(self, name: str = "tool_error_plugin") -> None:
        """Initialises the plugin.

        Args:
            name: Unique plugin name within the app.
        """
        super().__init__(name=name)

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        """Converts expected tool errors into a tool result the model can relay.

        Args:
            tool: The tool that failed.
            tool_args: The arguments it was called with.
            tool_context: The context of the failed call.
            error: The raised exception (or ``asyncio.CancelledError`` on cancellation,
                which is never recovered).

        Returns:
            ``{"status": "error", "user_message": ...}`` for ``UserFacingToolError``s,
            otherwise ``None`` so ADK re-raises the original error.
        """
        if not isinstance(error, UserFacingToolError):
            return None
        if isinstance(error, SpecialistTimeoutError):
            logger.warning(
                "Tool %s timed out in specialist %s after %.0fs (invocation %s, call %s).",
                tool.name,
                error.specialist,
                error.timeout_s,
                tool_context.invocation_id,
                tool_context.function_call_id,
            )
        else:
            logger.warning(
                "Tool %s failed with a user-facing error (invocation %s, call %s): %s",
                tool.name,
                tool_context.invocation_id,
                tool_context.function_call_id,
                error.user_message,
            )
        return {"status": ERROR_STATUS, "user_message": error.user_message}
