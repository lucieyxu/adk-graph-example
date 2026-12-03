"""Offline scripted model shared by the replay-style tests.

Every ``LlmAgent`` in the app resolves its model through ``canonical_model``; patching that
property with :class:`ScriptedLlm` keeps the real ADK orchestration (tool dispatch, workflow
graphs, HITL interrupts) while replacing only the model calls with per-agent scripts.
"""

import json
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import patch

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

COORDINATOR = "company_health_coordinator"
EXTRACTOR = "brief_extractor"
EDITOR = "brief_editor"
SYNTHESIZER = "report_synthesizer_agent"

DEFAULT_REPORT_TEXT = "# Comprehensive Company Health Report for Acme Corp"

_INSTRUCTION_MARKERS: tuple[tuple[str, str], ...] = (
    ("Senior Corporate Health Analyst", SYNTHESIZER),
    ("Brief Extraction Specialist", EXTRACTOR),
    ("Brief Editing Specialist", EDITOR),
)


def _agent_for(llm_request: LlmRequest) -> str:
    """Identifies the requesting agent from a distinctive phrase in its instructions."""
    config = llm_request.config
    instruction = str(config.system_instruction) if config and config.system_instruction else ""
    for marker, agent in _INSTRUCTION_MARKERS:
        if marker in instruction:
            return agent
    return COORDINATOR


class ScriptedLlm(BaseLlm):
    """A fake model replaying a per-agent script of responses.

    Attributes:
        scripts: Responses per agent name, consumed one per model call.
        synthesizer_text: The report text the synthesizer "writes" when it has no script.
        requests: Every request received, paired with the agent that sent it, in order.
    """

    scripts: dict[str, list[types.Content]] = {}
    synthesizer_text: str = DEFAULT_REPORT_TEXT
    requests: list[tuple[str, LlmRequest]] = []

    def calls(self, agent: str | None = None) -> list[str]:
        """Returns the agents whose model was invoked, optionally filtered to one agent."""
        return [name for name, _ in self.requests if agent is None or name == agent]

    def requests_for(self, agent: str) -> list[LlmRequest]:
        """Returns the requests one agent sent, in order."""
        return [request for name, request in self.requests if name == agent]

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        """Yields the next scripted response for the requesting agent."""
        agent = _agent_for(llm_request)
        self.requests.append((agent, llm_request))

        script = self.scripts.get(agent)
        if script:
            yield LlmResponse(content=script.pop(0))
            return
        if agent == SYNTHESIZER:
            yield LlmResponse(content=text(self.synthesizer_text))
            return
        raise AssertionError(f"{agent} model called more times than the script allows.")


@contextmanager
def scripted_model() -> Iterator[ScriptedLlm]:
    """Patches every LlmAgent to use one fresh :class:`ScriptedLlm`."""
    fake = ScriptedLlm(model="fake-model", scripts={}, requests=[])
    with patch.object(LlmAgent, "canonical_model", property(lambda self: fake)):
        yield fake


def text(value: str, role: str = "model") -> types.Content:
    """Builds a single-part text turn."""
    return types.Content(role=role, parts=[types.Part.from_text(text=value)])


def json_reply(payload: dict[str, Any]) -> types.Content:
    """Builds a model turn whose text is the JSON a structured-output agent returns."""
    return text(json.dumps(payload))


def tool_call(name: str, args: dict[str, Any], call_id: str) -> types.Content:
    """Builds a model turn that calls one tool."""
    return types.Content(
        role="model",
        parts=[types.Part(function_call=types.FunctionCall(name=name, args=args, id=call_id))],
    )


def hitl_response(interrupt_id: str, **fields: Any) -> types.Content:
    """Builds the user turn that answers a pending HITL interrupt."""
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    name="adk_request_input", response=fields, id=interrupt_id
                )
            )
        ],
    )


def request_text(llm_request: LlmRequest) -> str:
    """Concatenates every text part of a request's contents."""
    return "\n".join(
        part.text
        for content in llm_request.contents
        for part in (content.parts or [])
        if part.text
    )


def function_responses(llm_request: LlmRequest, name: str) -> list[dict[str, Any]]:
    """Returns the responses of every call to ``name`` visible in a request."""
    return [
        dict(part.function_response.response or {})
        for content in llm_request.contents
        for part in (content.parts or [])
        if part.function_response and part.function_response.name == name
    ]
