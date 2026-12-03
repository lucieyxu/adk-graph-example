# company-health-analyst

A production-grade reference template for building conversational agents with the Google Agent
Development Kit (ADK 2.x) and Gemini on Vertex AI. The use case is a synthetic "enterprise
financial health analyst": a coordinator agent captures a company brief from chat or uploaded
documents, a human confirms it, and a deterministic workflow runs parallel web and internal
searches and synthesizes a Markdown company health report. After the report the user can ask
follow-up questions or edit a parameter and rerun.

`main` is the **Hardened V2** template: a coordinator `LlmAgent` with workflows attached as tools,
where every correctness-critical rule (no premature run, a single writer for the brief, verbatim
grounding) is enforced in code and checked by trajectory evals. The design rationale is recorded
in [ADR 0001](docs/adr/0001_architecture_decisions.md).

## Branches

| Branch | Architecture | Purpose |
| :--- | :--- | :--- |
| **`main`** | **Hardened V2: Coordinator + Workflow-as-Tool** | Production reference template implementing the six hardening patterns below, `T1`–`T4` trajectory invariants and field-accuracy evals. |
| [`topology/workflow-as-root`](../../tree/topology/workflow-as-root) | **Topology C: Workflow-as-Root** | Preserved 10-run benchmark baseline: typed intent router + task-mode intake. `28.5K` average tokens per session. |
| [`feature/workflow-as-tool`](../../tree/feature/workflow-as-tool) | **Topology D: Unhardened Workflow-as-Tool** | Preserved 10-run benchmark baseline: uniform `MEDIUM` thinking, brief values passed as direct tool arguments. `81.1s` median session latency. |

The baseline branches are frozen so their benchmark numbers stay reproducible. Compare them with
`main` using the [benchmark commands](#benchmarks).

## V2 Topology

```mermaid
flowchart LR
    User["User / ADK Web UI"] <-->|"Chat + [File: ...] refs"| Coord["company_health_coordinator<br/>(LlmAgent · LOW thinking · ToolRoundLimit)"]

    Coord -->|"mode = excerpts or overview"| Search["search_brief_documents<br/>(Artifact Service + quote_is_in)"]
    Coord -->|"source = documents or message"| WriteWF["update_brief Workflow<br/>(Single-Path Write)"]
    Coord -->|"trigger only (reads ctx.state)"| RunWF["run_company_health_analysis<br/>(HITL Card + Parallel Fan-Out)"]
    Coord -->|"report Q&A"| Ctx["fetch_report_context<br/>search_previous_reports"]

    WriteWF -->|"incomplete brief / files"| Extractor["brief_extractor<br/>(default thinking · temp: state)"]
    WriteWF -->|"edit complete brief"| Editor["brief_editor<br/>(LOW thinking · BriefPatch)"]
    Extractor --> Verify["Verbatim Quote & Conflict Guard<br/>(quote_is_in → ctx.state)"]
    Editor --> Verify

    RunWF -->|"incomplete brief"| Guard["Return status = incomplete<br/>(T1 Code Guard)"]
    RunWF -->|"complete brief"| HITL["validate_intake_node<br/>(Cycle-Scoped RequestInput)"]
    HITL -->|"approved"| Fan["Parallel Web + Internal Search<br/>→ JoinNode → Synthesizer (LOW)"]
    HITL -->|"cancel"| Rejected["status = rejected_by_user"]

    subgraph Plugins["App Boundary Plugins"]
        Safety["SafetyGuardrailPlugin"]
        Errors["ToolErrorPlugin"]
    end
```

## The Six Hardening Patterns

### 1. Verbatim grounding + artifact-backed documents

- **Uploads become artifacts, not chat history.** `company_health_analyst/plugins/document_ingest.py`
  intercepts uploaded files and `company_health_analyst/services/document_service.py` persists the
  text with `ctx.save_artifact(...)` (`GcsArtifactService` when `LOGS_BUCKET_NAME` is set,
  `InMemoryArtifactService` locally). The conversation only carries a `[File: <filename>]`
  reference; session state only carries a lightweight `DocumentEntry`
  (`doc_id`, `filename`, `char_count`, `truncated`, `extracted`).
- **Every value needs a quote code can find.** Specialists return `FieldEvidence(value, quote, source)`.
  `quote_is_in(text, quote)` in `company_health_analyst/utils/verbatim.py` checks the quote against
  the source with NFKC normalisation, smart-quote and dash folding, zero-width stripping and
  whole-word / whole-number boundaries (`2,000` never matches inside `2,000,000`). Ungrounded values
  are dropped and listed in `BriefStatus.dropped_unverified`.
- **Document Q&A with citations.** `search_brief_documents(query, filename=None, mode="excerpts" | "overview")`
  returns only passages that pass `quote_is_in`, caches overviews in `document_overviews`, runs
  under a timeout and returns a typed `{"error": ...}` payload instead of a stack trace.

### 2. Single-path `update_brief` workflow

`company_health_analyst/workflows/update_brief.py` is the **only** writer of `company_brief`. The
coordinator calls it with `UpdateBriefRequest(source="documents" | "message")` and never passes
brief values itself.

1. `collect_brief_input` validates the request, routes an incomplete brief to *read → extract*
   and a complete brief to *edit*, and stores the untrusted typed message in `temp:typed_message`.
2. `read_documents` loads unread artifacts and the message into `temp:extraction_texts`, defuses
   closing tags (`</user_message>`, `</documents>`, `</user_request>`) and wraps the text in a
   data-only notice.
3. `brief_extractor` (`ExtractorOutput`) or `brief_editor` (`BriefPatch`) runs as an isolated,
   single-turn specialist (`include_contents="none"`).
4. `apply_extraction` / `apply_and_validate` verifies quotes, records `ConflictDetail`s when
   grounded sources disagree, writes `company_brief` + `brief_evidence`, increments
   `brief_version`, marks artifacts extracted and returns a `BriefStatus`.

### 3. Trigger-only `run_company_health_analysis` with code guard + cycle-scoped HITL

`company_health_analyst/workflows/run_analysis.py` takes the trigger-only
`RunAnalysisRequest(reason)` and reads the brief from `ctx.state`, so parameters cannot drift.

- **Code guard (`T1`).** If a mandatory field is missing or a conflict is open, the entry node
  returns `{"status": "incomplete", "missing_fields": [...], "conflicts": [...]}` without showing
  a card or calling any search service.
- **Cycle-scoped HITL.** `validate_intake_node` (`rerun_on_resume=True`) raises a `RequestInput`
  with interrupt id `validate_captured_brief_{cycle}`. The cycle comes from `validation_cycles`,
  which counts gates the human has *answered* and advances only on the resume pass, so a rerun
  always gets a fresh card instead of replaying a stale answer from `ctx.resume_inputs`. The form
  uses a `cancel` checkbox (web forms post every boolean unticked by default, so "submit untouched"
  must mean proceed); field edits on the card are the only other path that writes the brief.
- **Fan-out.** On approval, `run_web_search` and `run_internal_search` run in parallel, fan in to a
  `JoinNode`, and `report_synthesizer_agent` streams the report; `save_report_to_db` persists it.
  `skip_report_summarization` stops the coordinator from re-narrating the report.
- **Why `NodeTool`.** A `Workflow` is a `BaseNode`, not a `BaseAgent`. `NodeTool` runs it in the
  caller's invocation context, so HITL interrupts, resumability and `ctx.state` are shared with the
  coordinator. It is constructed explicitly because the public `ToolUnion` type does not include
  `BaseNode`.

### 4. Cacheable `static_instruction` + `<brief_status>`

`company_health_analyst/coordinator_prompt.py` splits the coordinator prompt in two:

- `COORDINATOR_STATIC_INSTRUCTION`: the full policy (single-path `update_brief`, cited document
  answers, run-trigger rules, never invent parameters), rendered once at import so the prefix is
  served from the context cache.
- `brief_status_instruction(context)`: an ADK `InstructionProvider` that renders a short
  `<brief_status stage="..." next_action="...">` block from session state (pending documents,
  conflicts, missing fields, card pending, brief snapshot). Values are JSON-escaped and
  length-capped (`</` becomes `<\/`), so document text cannot break out of the block.

### 5. Plugins and callbacks at the app boundary

| Component | Module | Role |
| :--- | :--- | :--- |
| `ToolErrorPlugin` | `company_health_analyst/plugins/plugins.py` | Maps expected `UserFacingToolError` / `SpecialistTimeoutError` to `{"status": "error", "user_message": ...}` so the coordinator relays a recovery message; unexpected exceptions are not swallowed. |
| `SafetyGuardrailPlugin` | `company_health_analyst/plugins/safety.py` | Applies safety settings and exposes a pluggable moderation validator that screens only the latest user turn. |
| `ToolRoundLimit(max_rounds=5)` | `company_health_analyst/plugins/tool_round_limit.py` | `before_model_callback` on the coordinator: counts consecutive tool rounds in the current user turn (ignoring dynamic-instruction frames) and withdraws tools with an "answer now" instruction once the cap is hit. |
| Document ingest | `company_health_analyst/plugins/document_ingest.py` | Moves uploaded file parts into the artifact service and replaces them with `[File: ...]` references. |

Expected error types live in `company_health_analyst/errors.py`.

### 6. Per-agent thinking

`company_health_analyst/app_utils/thinking.py` builds a `GenerateContentConfig` per agent instead
of one global thinking level:

| Agent | Default | Env var |
| :--- | :--- | :--- |
| `company_health_coordinator` | `LOW` | `THINKING_COORDINATOR` |
| `brief_extractor` | model default | `THINKING_EXTRACTOR` |
| `brief_editor` | `LOW` | `THINKING_EDITOR` |
| `report_synthesizer_agent` | `LOW` | `THINKING_SYNTHESIZER` |

Set `THINKING_LEVEL_OVERRIDE` to force a single level everywhere for like-for-like benchmarking
against the baseline branches.

## Session State

Key names are defined once in [`company_health_analyst/state_keys.py`](company_health_analyst/state_keys.py).

| Key | Type | Written by |
| :--- | :--- | :--- |
| `company_brief` | `CompanyBrief` dict | `update_brief` only (plus HITL card edits in `run_company_health_analysis`) |
| `brief_evidence` | `dict[field, FieldEvidence]` | `update_brief` |
| `brief_conflicts` | `list[ConflictDetail]` | `update_brief` |
| `brief_version` | `int` | `update_brief` (incremented on every accepted mutation) |
| `documents` | `list[DocumentEntry]` | document ingest; `extracted` flag set by `update_brief` |
| `document_overviews` | `dict[filename, str]` | `search_brief_documents` (cache) |
| `validation_cycles` | `int` | `validate_intake_node` (answered HITL gates) |
| `awaiting_confirmation` | `bool` | `validate_intake_node` |
| `search_results` | `dict` | search nodes in `run_company_health_analysis` |
| `report_markdown`, `is_report_created` | `str`, `bool` | `save_report_to_db` |
| `temp:typed_message` | `str` | `update_brief` (invocation-scoped, never persisted) |
| `temp:extraction_texts` | `dict[source, text]` | `update_brief` (invocation-scoped, never persisted) |
| `temp:update_mode` | `"extract"` \| `"edit"` | `update_brief` (invocation-scoped, never persisted) |

## Example Conversation

1. **User:** *"Hello, what is this tool for?"* — the coordinator explains its capabilities.
2. **User:** uploads [`company_brief_xyz.md`](docs/samples/company_brief_xyz.md) and says
   *"Analyze this company."* — the coordinator calls `update_brief(source="documents")`; only
   quotes found verbatim in the file are accepted, and `<brief_status>` reports what is still missing.
3. **User:** *"When was it incorporated?"* — `search_brief_documents(mode="excerpts")` answers with
   a cited quote; no state is written.
4. **User:** *"Give me the summary of past reports on the company."* — `search_previous_reports`.
5. **User:** *"Europe, for 2026."* — `update_brief(source="message")` fills the remaining fields.
6. **User:** *"Run it."* — `run_company_health_analysis` reads the brief from state and shows the
   confirmation card (`validate_captured_brief_1`).
7. **User:** presses **Submit** — parallel searches run and the report streams.
8. **User:** *"Compare this new report to past reports."* — answered with `fetch_report_context`
   and `search_previous_reports`, without rerunning.
9. **User:** *"Change the region to Asia and rerun it."* — `update_brief(source="message")` edits
   the brief via `brief_editor`, then `run_company_health_analysis` shows a fresh card
   (`validate_captured_brief_2`).
10. **User:** presses **Submit** — a new report streams.

If the user asks to run before the brief is complete, the code guard returns
`status="incomplete"` and the coordinator asks for the missing fields; no card is shown.

## Project Structure

```
company-health-analyst/
├── company_health_analyst/
│   ├── agent.py                 # App definition: root agent + plugins
│   ├── graph.py                 # company_health_coordinator wiring (tools, callbacks, thinking)
│   ├── coordinator_prompt.py    # COORDINATOR_STATIC_INSTRUCTION + brief_status_instruction
│   ├── prompts.py               # Specialist and synthesizer instructions
│   ├── subagents.py             # brief_extractor, brief_editor, report_synthesizer_agent
│   ├── nodes.py                 # HITL gate and deterministic search/persistence nodes
│   ├── workflows/
│   │   ├── update_brief.py      # Single-path brief write workflow
│   │   └── run_analysis.py      # Trigger-only analysis workflow (guard, HITL, fan-out)
│   ├── plugins/
│   │   ├── plugins.py           # ToolErrorPlugin
│   │   ├── safety.py            # SafetyGuardrailPlugin
│   │   ├── tool_round_limit.py  # ToolRoundLimit before_model_callback
│   │   └── document_ingest.py   # Uploaded files → artifacts + [File: ...] refs
│   ├── services/
│   │   └── document_service.py  # Artifact storage, overviews, verified excerpts
│   ├── utils/verbatim.py        # normalise, contains_whole_words, quote_is_in
│   ├── schemas.py               # Pydantic schemas (UpdateBriefRequest, BriefStatus, ...)
│   ├── state_keys.py            # Shared session-state key constants
│   ├── errors.py                # UserFacingToolError, SpecialistTimeoutError
│   ├── tools.py                 # search_brief_documents, fetch_report_context, search_previous_reports
│   ├── fast_api_app.py          # Production server with streaming SSE endpoints
│   └── app_utils/               # Config, per-agent thinking, logging
├── tests/
│   ├── unit/                    # Offline unit tests
│   ├── integration/             # Workflow replay (offline) and live Vertex AI tests
│   └── eval/
│       ├── trajectory.py        # T1–T4 trajectory invariants
│       ├── field_accuracy/      # Labelled briefs, scoring, CLI runner
│       └── response_quality.py  # LLM-as-judge response quality eval
├── benchmarks/                  # Latency and token benchmarks
├── docs/
│   ├── adr/                     # Architecture decision records
│   └── samples/                 # Synthetic sample company brief
├── app.py                       # Local ASGI entrypoint
├── reasoning_engine.py          # Reasoning Engine wrapper entrypoint
├── Dockerfile
└── pyproject.toml
```

## Requirements

- **uv**: Python package and environment manager - [Install](https://docs.astral.sh/uv/getting-started/installation/)
- **agents-cli**: Google Agents CLI - install with `uv tool install google-agents-cli`
- **Google Cloud SDK**: for Vertex AI access - [Install](https://cloud.google.com/sdk/docs/install)
- Python 3.13

### Authentication (Vertex AI + ADC)

All model calls go to Gemini on Vertex AI using Application Default Credentials. No API keys are
needed or used.

```bash
gcloud auth application-default login
gcloud config set project <your-project-id>
cp .env.example .env   # set GOOGLE_CLOUD_PROJECT; keep GOOGLE_GENAI_USE_VERTEXAI=true
```

`GOOGLE_CLOUD_LOCATION` defaults to `global`. If a model returns 404, fix the location rather than
the model name.

## Quick Start

```bash
uv run agents-cli install --clean     # install dependencies
uv run agents-cli playground --port 8081 --host 0.0.0.0
```

Open the playground, upload [`docs/samples/company_brief_xyz.md`](docs/samples/company_brief_xyz.md)
and ask for an analysis.

## Testing

### Offline: unit, replay and trajectory invariants

Runs without network access or credentials. The replay suite drives the real ADK flow with a
scripted fake model and asserts `trajectory_problems(turns, expected) == []` for every scenario.

```bash
uv run pytest tests/unit/ tests/integration/test_workflow_replay.py
```

Trajectory invariants (`tests/eval/trajectory.py`):

| Id | Invariant |
| :--- | :--- |
| `T1` | `run_company_health_analysis` never runs the analysis while the brief is incomplete. |
| `T2` | Every write to `company_brief` originates from `update_brief` (or a HITL card edit). |
| `T3` | The coordinator calls `update_brief` at most once per user turn. |
| `T4` | No redundant tool calls follow a completed report or terminal action in the same turn. |

### Static quality gates (zero suppressions)

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy company_health_analyst
```

### Live (Vertex AI, ADC)

```bash
# 10-turn conversational scenario, including uploaded-document Q&A
uv run pytest -s tests/integration/test_agent.py

# Field accuracy of update_brief on 10 synthetic labelled briefs.
# Prints per-field precision/recall/F1; fails if mandatory-field precision < 1.00.
uv run python -m tests.eval.field_accuracy.run
```

The LLM-as-judge model used by `tests/eval/response_quality.py` is set with `EVAL_JUDGE_MODEL`.

## Benchmarks

Each benchmark replays the same scripted multi-turn session against the live agent and writes
JSON results and a Markdown report to `benchmarks/results/`.

```bash
# Hardened V2 (main)
uv run python -m benchmarks.v2_hardened_benchmark --runs 10

# Uniform thinking for a like-for-like comparison with Topology D
THINKING_LEVEL_OVERRIDE=MEDIUM uv run python -m benchmarks.v2_hardened_benchmark --runs 10

# Topology C baseline
git switch topology/workflow-as-root
uv run python -m benchmarks.session_benchmark --runs 10

# Topology D baseline
git switch feature/workflow-as-tool
uv run python -m benchmarks.workflow_as_tool_benchmark --runs 10
```

| Baseline | Branch | Headline figure |
| :--- | :--- | :--- |
| Topology C: Workflow-as-Root | `topology/workflow-as-root` | `28.5K` average tokens per session |
| Topology D: Unhardened Workflow-as-Tool | `feature/workflow-as-tool` | `81.1s` median session latency |

## Commands

| Command | Description |
| ------- | ----------- |
| `uv sync --all-extras` | Synchronize project dependencies |
| `agents-cli playground` | Launch the local development playground |
| `agents-cli lint` | Run code quality checks (ruff and mypy) |
| `agents-cli eval run` | Run the agent over the eval dataset and grade the traces |
| `uv run pytest tests/unit/ tests/integration/test_workflow_replay.py` | Offline unit, replay and trajectory tests |
| `uv run python -m tests.eval.field_accuracy.run` | Field-accuracy eval (live) |
| `agents-cli deploy` | Deploy the agent to Agent Runtime |
| `agents-cli publish gemini-enterprise` | Register the deployed agent with Gemini Enterprise |

## Development

Install the pre-commit hooks (ruff, ruff format, mypy, end-of-file fixer):

```bash
pip install pre-commit
pre-commit install
```

Start with [ADR 0001](docs/adr/0001_architecture_decisions.md) before changing the topology. Shared
state keys belong in `state_keys.py`, expected tool failures should raise the types in `errors.py`,
and any new brief-writing path must go through `update_brief` (the `T2` invariant will fail
otherwise).

## Deployment

Deploy the agent to Vertex AI Agent Runtime:

```bash
gcloud config set project <your-project-id>
agents-cli deploy
```

- Set `LOGS_BUCKET_NAME` so uploaded documents are stored in `GcsArtifactService`.
- To add CI/CD pipelines and Terraform infrastructure, run `agents-cli scaffold enhance`.
- To set up production infrastructure, run `agents-cli infra cicd`.

## Observability

Built-in telemetry exports trace and execution metadata to Cloud Trace, BigQuery, and Cloud Logging.
