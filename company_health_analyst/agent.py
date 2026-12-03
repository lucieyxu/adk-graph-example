from google.adk.apps import App, ResumabilityConfig

from company_health_analyst.graph import root_agent
from company_health_analyst.plugins.document_ingest import DocumentIngestPlugin
from company_health_analyst.plugins.plugins import ToolErrorPlugin
from company_health_analyst.plugins.safety import SafetyGuardrailPlugin

# Plugins run at the app boundary for every agent: uploads are stored as artifacts before
# the message is persisted, the latest user turn is screened, and expected tool failures
# become user-facing status dicts instead of tracebacks.
app = App(
    root_agent=root_agent,
    name="company_health_analyst",
    plugins=[DocumentIngestPlugin(), SafetyGuardrailPlugin(), ToolErrorPlugin()],
    resumability_config=ResumabilityConfig(is_resumable=True),
)
