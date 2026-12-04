"""The ``run_company_health_analysis`` workflow: guard, HITL confirmation, search, report.

Trigger-only: the coordinator passes no brief values. The brief is read from session state
(written exclusively by ``update_brief`` or the confirmation form)::

    START -> check_brief_ready --incomplete--> report_incomplete_brief
                               --ready-------> validate_intake_node --searches--> web + internal
                                               -> join -> format -> synthesizer -> save_report_to_db

The guard enforces invariant T1 in code: an incomplete or conflicted brief returns
``status='incomplete'`` without showing a confirmation card or calling any search service.
"""

import logging
from typing import Any

from google.adk import Event, Workflow
from google.adk.agents.context import Context
from google.adk.events.event_actions import EventActions
from google.adk.events.request_input import RequestInput
from google.adk.workflow import JoinNode, node
from google.genai import types
from pydantic import BaseModel

from company_health_analyst import state_keys as sk
from company_health_analyst.schemas import (
    MANDATORY_FIELDS,
    FieldEvidence,
    IntakeValidationResponse,
    RunAnalysisRequest,
    SearchResultItem,
)
from company_health_analyst.services import MockInternalService, MockSearchService
from company_health_analyst.subagents import report_synthesizer_agent
from company_health_analyst.workflows.brief_state import (
    field_value,
    missing_fields,
    read_brief,
    read_conflicts,
    read_evidence,
)

logger = logging.getLogger(__name__)

PIPELINE_TOOL_NAME = "run_company_health_analysis"

ROUTE_READY = "ready"
ROUTE_INCOMPLETE = "incomplete"
ROUTE_SEARCHES = "searches"

INCOMPLETE_STATUS = "incomplete"
"""Tool status when the brief is missing fields or has open conflicts; nothing ran."""

REJECTED_STATUS = "rejected_by_user"
"""Marks a pipeline run the human declined at the validation gate.

Returned as the tool result so a later coordinator turn can see the analysis did not
run, rather than answering follow-ups about a report that does not exist.
"""

REJECTED_MESSAGE = (
    "You cancelled this analysis at the confirmation step, so nothing was searched and "
    "no report was produced. Tell me what to change and I will set it up again."
)
"""Shown to the user when they cancel from the validation form."""

CONFIRMATION_FORM_SOURCE = "confirmation_form"
"""Evidence source for a value the human typed into the confirmation form."""


async def check_brief_ready(ctx: Context) -> Event:
    """Entry guard: only a complete, conflict-free brief may reach the confirmation card.

    Args:
        ctx: The workflow context.

    Returns:
        An event routed to ``incomplete`` carrying the status the coordinator relays, or
        routed to ``ready`` carrying the brief to confirm.
    """
    brief = read_brief(ctx.state)
    conflicts = read_conflicts(ctx.state)
    unset = [field for field in MANDATORY_FIELDS if field_value(brief, field) is None]
    if unset or conflicts:
        status = {
            "status": INCOMPLETE_STATUS,
            "missing_fields": missing_fields(brief, conflicts),
            "conflicts": [conflict.model_dump() for conflict in conflicts],
        }
        logger.info("Analysis blocked by guard: %s", status)
        return Event(output=status, actions=EventActions(route=ROUTE_INCOMPLETE))
    return Event(output=brief.model_dump(), actions=EventActions(route=ROUTE_READY))


async def report_incomplete_brief(node_input: dict[str, Any]) -> dict[str, Any]:
    """Terminal node returning the guard's status as the tool result.

    A workflow's result is its terminal node's output, so the guard's verdict is passed
    through a node with no outgoing edges.

    Args:
        node_input: The incomplete status built by ``check_brief_ready``.

    Returns:
        The same status, unchanged.
    """
    return node_input


def _record_form_overrides(ctx: Context, before: dict[str, Any], after: dict[str, Any]) -> None:
    """Records evidence and bumps ``brief_version`` for values changed on the form."""
    changed = [
        field
        for field in MANDATORY_FIELDS
        if after.get(field) and after.get(field) != before.get(field)
    ]
    if not changed:
        return
    evidence = read_evidence(ctx.state)
    for field in changed:
        value = str(after[field])
        evidence[field] = FieldEvidence(value=value, quote=value, source=CONFIRMATION_FORM_SOURCE)
    ctx.state[sk.BRIEF_EVIDENCE] = {f: ev.model_dump() for f, ev in evidence.items()}
    ctx.state[sk.BRIEF_VERSION] = int(ctx.state.get(sk.BRIEF_VERSION) or 0) + 1


@node(name="validate_intake_node", rerun_on_resume=True)
async def validate_intake_node(node_input: Any, ctx: Context) -> Event | RequestInput | None:
    """Validates the brief with a human before any searching begins.

    ``node_input`` is the brief the guard approved; when it is unusable (e.g. a rerun
    without input), the brief is read from session state.

    Args:
        node_input: The brief dict (or model) for this analysis run.
        ctx: The ADK workflow context.

    Returns:
        RequestInput when awaiting human approval/edits; an Event routed to 'searches'
        with the confirmed brief when the human approves; or an unrouted Event carrying
        REJECTED_STATUS when the human declines, which ends the run without searching.
    """
    brief_data = node_input
    if isinstance(brief_data, BaseModel):
        brief_data = brief_data.model_dump()
    elif not isinstance(brief_data, dict):
        brief_data = ctx.state.get(sk.COMPANY_BRIEF) or {}

    # Cycle-scoped interrupt IDs keep each pipeline invocation asking for its own
    # confirmation. A static ID would find the previous cycle's answer already present
    # in ctx.resume_inputs and silently skip the HITL step with stale parameters.
    #
    # `validation_cycles` counts gates the human has ANSWERED, approved or declined,
    # and is only advanced on the resume pass. That keeps the ID stable across this
    # node's interrupt/resume pair (it reruns on resume) while still advancing between
    # runs. Counting approvals only would let a declined run reuse its own ID on the
    # retry, rediscover its own rejection in resume_inputs, and decline again without
    # ever asking the human.
    cycle = ctx.state.get(sk.VALIDATION_CYCLES, 0) + 1
    interrupt_id = f"validate_captured_brief_{cycle}"

    # Step 1: Interrupt if human input is not yet received
    if not ctx.resume_inputs or interrupt_id not in ctx.resume_inputs:
        msg = (
            "Please review and confirm the captured company parameters before analysis begins:\n"
            f"- Company Name: {brief_data.get('company_name', '')}\n"
            f"- Timeframe: {brief_data.get('time_span', '')}\n"
            f"- Region: {brief_data.get('region', '')}"
        )
        ctx.state[sk.AWAITING_CONFIRMATION] = True
        return RequestInput(
            interrupt_id=interrupt_id,
            message=msg,
            payload=brief_data,
            response_schema=IntakeValidationResponse,
        )

    # Step 2: Resume with human validation input
    resume_data = ctx.resume_inputs[interrupt_id]
    form_fields = {
        k: v for k, v in brief_data.items() if k in IntakeValidationResponse.model_fields
    }
    if isinstance(resume_data, IntakeValidationResponse):
        validated = resume_data
    elif isinstance(resume_data, dict):
        # Filter out empty or null values so blank form fields in the UI
        # do not overwrite the parameters the coordinator captured.
        overrides = {
            k: v
            for k, v in resume_data.items()
            if v is not None and (not isinstance(v, str) or v.strip() != "")
        }
        validated = IntakeValidationResponse(**{**form_fields, **overrides})
    else:
        validated = IntakeValidationResponse(**form_fields)

    # The gate is now answered either way, so retire this cycle before branching.
    ctx.state[sk.VALIDATION_CYCLES] = cycle
    ctx.state[sk.AWAITING_CONFIRMATION] = False

    if validated.cancel:
        logger.info("Intake cancelled by human (cycle %d): %s", cycle, brief_data)
        # The coordinator is not re-invoked once this tool resumes, so the node has to
        # address the user itself or the turn ends in silence. `content` is what the
        # client renders; `output` is what the tool call returns.
        #
        # No route either: every outgoing edge of this node is gated on 'searches', so
        # an unrouted event ends the workflow here without searching. The declined
        # parameters are deliberately not written to company_brief.
        return Event(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=REJECTED_MESSAGE)],
            ),
            output={
                "status": REJECTED_STATUS,
                "rejected_parameters": brief_data,
                "message": REJECTED_MESSAGE,
            },
        )

    # The form may override any mandatory field; other brief fields are carried over.
    confirmed = {field: getattr(validated, field) for field in MANDATORY_FIELDS}
    confirmed_brief = {**brief_data, **confirmed}
    _record_form_overrides(ctx, brief_data, confirmed_brief)
    ctx.state[sk.COMPANY_BRIEF] = confirmed_brief
    logger.info("Intake validated by human (cycle %d): %s", cycle, confirmed_brief)

    return Event(output=confirmed_brief, actions=EventActions(route=ROUTE_SEARCHES))


def _brief_search_args(ctx: Context) -> tuple[str, str, str]:
    """Returns (company, region, time_span) from the confirmed brief in state."""
    brief = read_brief(ctx.state)
    return brief.company_name or "", brief.region or "", brief.time_span or ""


def run_web_search(ctx: Context) -> list[SearchResultItem]:
    """Deterministic node fetching public corporate filings and news.

    Args:
        ctx: The ADK workflow context.

    Returns:
        List of web search result items.
    """
    company, region, time_span = _brief_search_args(ctx)
    results = MockSearchService.search_web(company=company, region=region, time_span=time_span)
    logger.info("run_web_search returned %d items for company '%s'.", len(results), company)
    return results


def run_internal_search(ctx: Context) -> list[SearchResultItem]:
    """Deterministic node fetching internal company reports and financial archives.

    Args:
        ctx: The ADK workflow context.

    Returns:
        List of internal database search result items.
    """
    company, region, time_span = _brief_search_args(ctx)
    results = MockInternalService.search_internal(
        company=company, region=region, time_span=time_span
    )
    logger.info("run_internal_search returned %d items for company '%s'.", len(results), company)
    return results


def format_search_inputs(node_input: dict[str, Any], ctx: Context) -> str:
    """Formats parallel search outputs into a text prompt for the synthesizer.

    Args:
        node_input: Dictionary of outputs from upstream search nodes keyed by node name.
        ctx: The ADK workflow context.

    Returns:
        Formatted text string of search results for the synthesizer agent.
    """
    web_items: list[Any] = node_input.get("run_web_search", [])
    internal_items: list[Any] = node_input.get("run_internal_search", [])

    ctx.state[sk.SEARCH_RESULTS] = {
        "web": [item.model_dump() if hasattr(item, "model_dump") else item for item in web_items],
        "internal": [
            item.model_dump() if hasattr(item, "model_dump") else item for item in internal_items
        ],
    }

    prompt_sections: list[str] = ["### PUBLIC WEB SEARCH RESULTS:"]
    for i, item in enumerate(web_items):
        title = getattr(item, "title", str(item))
        snippet = getattr(item, "snippet", "")
        url = getattr(item, "url", "N/A") or "N/A"
        prompt_sections.append(f"{i + 1}. **{title}**\n   {snippet}\n   URL: {url}")

    prompt_sections.append("\n### INTERNAL DATABASE SEARCH RESULTS:")
    for i, item in enumerate(internal_items):
        title = getattr(item, "title", str(item))
        snippet = getattr(item, "snippet", "")
        prompt_sections.append(f"{i + 1}. **{title}**\n   {snippet}")

    return "\n".join(prompt_sections)


def save_report_to_db(node_input: Any, ctx: Context) -> str:
    """Saves the synthesized report to state/db and marks report as complete.

    Args:
        node_input: Output from report_synthesizer_agent (Event, types.Content, or str).
        ctx: The ADK workflow context.

    Returns:
        The markdown string of the synthesized report.
    """
    report_text = ""
    if isinstance(node_input, Event):
        report_text = str(node_input.output or "")
    elif isinstance(node_input, types.Content):
        parts = node_input.parts or []
        report_text = "".join(part.text or "" for part in parts if getattr(part, "text", None))
    elif hasattr(node_input, "parts"):
        parts_list = getattr(node_input, "parts") or []
        report_text = "".join(
            getattr(part, "text", "") or "" for part in parts_list if getattr(part, "text", None)
        )
    else:
        report_text = str(node_input)

    ctx.state[sk.REPORT_MARKDOWN] = report_text
    ctx.state[sk.IS_REPORT_CREATED] = True

    logger.info("Report saved to state context successfully.")
    return report_text


join_search_results = JoinNode(name="join_search_results")

# On the ready path the pipeline halts at `validate_intake_node` for human confirmation, so
# the tool pauses the invocation and resumes into a later turn. Two consequences shape the
# nodes inside it: the coordinator is NOT called again once the tool resumes, and
# `after_tool_callback` never fires for it. Anything the user must see on completion has to
# be emitted by a node here, as `report_synthesizer_agent` and the validation gate both do.
# The incomplete path returns immediately, so the coordinator relays that status itself.
run_analysis_workflow = Workflow(
    name=PIPELINE_TOOL_NAME,
    description=(
        "Runs the full company health analysis on the brief stored in session state: "
        "parallel public web and internal archive search, then synthesis into a markdown "
        "report. Takes no brief values. If the brief is missing fields or has unresolved "
        "conflicts it returns status 'incomplete' and does nothing. Otherwise it prompts the "
        "user to confirm the brief on a form before doing any work, and streams the finished "
        "report to them. Call this to generate a report, or to regenerate one after the "
        "brief changed."
    ),
    input_schema=RunAnalysisRequest,
    edges=[
        ("START", check_brief_ready),
        (
            check_brief_ready,
            {ROUTE_READY: validate_intake_node, ROUTE_INCOMPLETE: report_incomplete_brief},
        ),
        (
            validate_intake_node,
            {ROUTE_SEARCHES: (run_web_search, run_internal_search)},
        ),
        (run_web_search, join_search_results),
        (run_internal_search, join_search_results),
        (join_search_results, format_search_inputs),
        (format_search_inputs, report_synthesizer_agent),
        (report_synthesizer_agent, save_report_to_db),
    ],
)
