from google.genai import types as genai_types
from google.adk.agents import LlmAgent

from company_health_analyst.app_utils.config import (
    AGENT_MODEL,
    THINKING_EDITOR,
    THINKING_EXTRACTOR,
    THINKING_SYNTHESIZER,
)
from company_health_analyst.prompts import PromptTemplate
from company_health_analyst.schemas import BriefPatch, ExtractorOutput
from company_health_analyst.workflows.specialist_payload import inject_specialist_payload

# Both brief specialists are isolated single-turn agents: `include_contents="none"` keeps the
# conversation out of their context, and `inject_specialist_payload` replaces the request
# contents with the data-only XML payload built from `temp:` state. Their structured output
# is verified verbatim by the update_brief workflow before anything reaches session state.

brief_extractor = LlmAgent(
    name="brief_extractor",
    model=AGENT_MODEL,
    mode="single_turn",
    description="Extracts brief fields with verbatim quotes from documents and messages.",
    instruction=PromptTemplate.BRIEF_EXTRACTOR,
    include_contents="none",
    output_schema=ExtractorOutput,
    before_model_callback=inject_specialist_payload,
    generate_content_config=genai_types.GenerateContentConfig(thinking_config=THINKING_EXTRACTOR),
)

brief_editor = LlmAgent(
    name="brief_editor",
    model=AGENT_MODEL,
    mode="single_turn",
    description="Turns a user's typed edit into a verbatim-grounded brief patch.",
    instruction=PromptTemplate.BRIEF_EDITOR,
    include_contents="none",
    output_schema=BriefPatch,
    before_model_callback=inject_specialist_payload,
    generate_content_config=genai_types.GenerateContentConfig(thinking_config=THINKING_EDITOR),
)

report_synthesizer_agent = LlmAgent(
    name="report_synthesizer_agent",
    model=AGENT_MODEL,
    instruction=PromptTemplate.REPORT_SYNTHESIZER,
    generate_content_config=genai_types.GenerateContentConfig(thinking_config=THINKING_SYNTHESIZER),
)
