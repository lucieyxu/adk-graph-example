import os

from dotenv import load_dotenv
from google.genai import types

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

# Per-agent thinking, passed as-is to each agent's GenerateContentConfig. Routing, editing
# and synthesis stay fast at LOW; the extractor keeps the model default to protect precision
# on multi-page, multi-source extraction. gemini-3.8-flash rejects MINIMAL.
THINKING_COORDINATOR = types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)
THINKING_EXTRACTOR = types.ThinkingConfig()
THINKING_EDITOR = types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)
THINKING_SYNTHESIZER = types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)
