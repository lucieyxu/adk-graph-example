from typing import Any

from google.adk.agents import LlmAgent
from google.adk.tools.base_tool import BaseTool

# NodeTool is the supported way to expose a Workflow as a tool: LlmAgent wraps any BaseNode
# passed in `tools=[...]` with exactly this class. We construct it explicitly because the
# public `ToolUnion` alias does not yet include BaseNode, so `tools=[workflow]` is correct at
# runtime but fails type checking, and the project forbids suppressions.
from google.adk.tools._node_tool import NodeTool
from google.adk.tools.tool_context import ToolContext

from company_health_analyst.app_utils.config import AGENT_MODEL, THINKING_COORDINATOR
from company_health_analyst.app_utils.thinking import thinking_config
from company_health_analyst.coordinator_prompt import (
    COORDINATOR_STATIC_INSTRUCTION,
    brief_status_instruction,
)
from company_health_analyst.plugins.tool_round_limit import ToolRoundLimit
from company_health_analyst.tools import (
    fetch_report_context,
    search_brief_documents,
    search_previous_reports,
)
from company_health_analyst.workflows.run_analysis import (
    INCOMPLETE_STATUS,
    PIPELINE_TOOL_NAME,
    run_analysis_workflow,
)
from company_health_analyst.workflows.update_brief import (
    UPDATE_BRIEF_TOOL_NAME,
    update_brief_workflow,
)

__all__ = [
    "PIPELINE_TOOL_NAME",
    "UPDATE_BRIEF_TOOL_NAME",
    "root_agent",
    "run_analysis_workflow",
    "skip_report_summarization",
    "update_brief_workflow",
]


async def skip_report_summarization(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
    tool_response: dict[str, Any],
) -> None:
    """Stops the coordinator from re-narrating the report the pipeline already streamed.

    When the human approves, the pipeline runs to completion and the coordinator IS
    invoked once more with the report as the tool result; without this it re-emits the
    whole markdown document through a second model call.

    An ``incomplete`` result is left alone: nothing was streamed, so the coordinator must
    explain which fields are missing or conflicting. The declined path never reaches this
    callback -- that run ends inside the graph and the coordinator is not invoked at all,
    which is why ``validate_intake_node`` emits its own user-visible content.

    Args:
        tool: The tool that was called.
        args: The arguments it was called with.
        tool_context: Context carrying the actions applied to this tool call.
        tool_response: The tool's response.

    Returns:
        None, so the callback chain continues and the tool response is left unmodified.
    """
    if tool.name != PIPELINE_TOOL_NAME:
        return None
    if isinstance(tool_response, dict) and tool_response.get("status") == INCOMPLETE_STATUS:
        return None
    tool_context.actions.skip_summarization = True
    return None


MAX_TOOL_ROUNDS = 5
"""Tool rounds the coordinator may chain in one user turn before it must answer in text."""

# The policy is a byte-stable `static_instruction` (cacheable across turns and sessions);
# the per-turn <brief_status> block is the dynamic `instruction`, rendered from state.
root_agent = LlmAgent(
    name="company_health_coordinator",
    model=AGENT_MODEL,
    static_instruction=COORDINATOR_STATIC_INSTRUCTION,
    instruction=brief_status_instruction,
    tools=[
        NodeTool(node=update_brief_workflow),
        NodeTool(node=run_analysis_workflow),
        search_brief_documents,
        fetch_report_context,
        search_previous_reports,
    ],
    before_model_callback=ToolRoundLimit(max_rounds=MAX_TOOL_ROUNDS),
    after_tool_callback=skip_report_summarization,
    generate_content_config=thinking_config(THINKING_COORDINATOR),
)
