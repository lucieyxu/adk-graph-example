import os

from dotenv import load_dotenv
from google.genai import types

from company_health_analyst.app_utils.thinking import resolve_thinking_level

load_dotenv()

ENV = os.getenv("ENV", "dev")

GCP_PROJECT_ID = (
    os.getenv("CLOUDSDK_CORE_PROJECT")
    or os.getenv("GCP_PROJECT_ID")
    or os.getenv("GOOGLE_CLOUD_PROJECT")
    or ""
)

GCP_LOCATION = os.getenv("GOOGLE_CLOUD_LOCATION") or os.getenv("GCP_LOCATION") or "global"

AGENT_MODEL = os.getenv("AGENT_MODEL", "gemini-3.8-flash")

# Per-agent thinking levels (None = model default). Each is overridable through its own
# environment variable, and THINKING_LEVEL_OVERRIDE forces one level on every agent for
# like-for-like benchmarking. gemini-3.8-flash rejects MINIMAL.
AGENT_THINKING_DEFAULTS: dict[str, types.ThinkingLevel | None] = {
    "THINKING_COORDINATOR": types.ThinkingLevel.LOW,
    # Model default protects precision on multi-page, multi-source extraction.
    "THINKING_EXTRACTOR": None,
    "THINKING_EDITOR": types.ThinkingLevel.LOW,
    "THINKING_SYNTHESIZER": types.ThinkingLevel.LOW,
}

THINKING_COORDINATOR = resolve_thinking_level(
    "THINKING_COORDINATOR", AGENT_THINKING_DEFAULTS["THINKING_COORDINATOR"], os.environ
)
THINKING_EXTRACTOR = resolve_thinking_level(
    "THINKING_EXTRACTOR", AGENT_THINKING_DEFAULTS["THINKING_EXTRACTOR"], os.environ
)
THINKING_EDITOR = resolve_thinking_level(
    "THINKING_EDITOR", AGENT_THINKING_DEFAULTS["THINKING_EDITOR"], os.environ
)
THINKING_SYNTHESIZER = resolve_thinking_level(
    "THINKING_SYNTHESIZER", AGENT_THINKING_DEFAULTS["THINKING_SYNTHESIZER"], os.environ
)
