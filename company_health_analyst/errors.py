"""Expected, user-facing error types raised by root tools and workflows.

``ToolErrorPlugin`` converts these into ``{"status": "error", "user_message": ...}`` tool
results so the coordinator can relay a recovery message instead of a stack trace. Any
other exception type is treated as unexpected and propagates.
"""


class UserFacingToolError(Exception):
    """An expected tool failure whose message is safe to show the user.

    Attributes:
        user_message: Plain-language explanation and suggested next step.
    """

    def __init__(self, user_message: str) -> None:
        """Initialises the error.

        Args:
            user_message: Plain-language explanation and suggested next step.
        """
        super().__init__(user_message)
        self.user_message = user_message


class SpecialistTimeoutError(UserFacingToolError):
    """A specialist model call (extractor, editor, summariser) exceeded its time budget."""

    def __init__(self, specialist: str, timeout_s: float) -> None:
        """Initialises the error.

        Args:
            specialist: Name of the specialist that timed out.
            timeout_s: The budget that was exceeded, in seconds.
        """
        super().__init__(
            f"The {specialist} step took longer than {timeout_s:.0f}s and was stopped. "
            "Please try again, or share a shorter document or message."
        )
        self.specialist = specialist
        self.timeout_s = timeout_s
