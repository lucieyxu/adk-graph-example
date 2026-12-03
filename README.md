# company-health-analyst

A production-grade reference template for building conversational agents with the Google Agent
Development Kit (ADK 2.x) and Gemini on Vertex AI. The use case is a synthetic "enterprise
financial health analyst": a coordinator agent captures a company brief from chat or uploaded
documents, a human confirms it, and a deterministic workflow runs parallel web and internal
searches and synthesizes a Markdown company health report. After the report the user can ask
follow-up questions or edit a parameter and rerun.

`main` is the **Hardened V2** template: a coordinator `LlmAgent` with workflows attached as tools,
where every correctness-critical rule (no premature run, a single writer for the brief, verbatim
grounding) is enforced in code and checked by trajectory invariants. The design rationale is
recorded in [ADR 0001](docs/adr/0001_architecture_decisions.md).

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
    User["User / ADK Web UI"] <-->|"Chat + [File: ...] tokens"| Coord["company_health_coordinator<br/>(LlmAgent · LOW thinking · ToolRoundLimit)"]

    Coord -->|"mode = excerpts or overview"| Search["search_brief_documents<br/>(Artifact Service + quote_is_in)"]
    Coord -->|"source = documents or message"| WriteWF["update_brief Workflow<br/>(Single-Path Write)"]
    Coord -->|"trigger only (reads ctx.state)"| RunWF["run_company_health_analysis Workflow<br/>(Guard + HITL Card + Parallel Fan-Out)"]
    Coord -->|"report Q&A"| Ctx["fetch_report_context<br/>search_previous_reports"]

    WriteWF -->|"extract: documents, or brief incomplete"| Extractor["brief_extractor<br/>(model-default thinking · ExtractorOutput)"]
    WriteWF -->|"edit: message on a filled brief"| Editor["brief_editor<br/>(LOW thinking · BriefPatch)"]
    Extractor --> Verify["apply_extraction / apply_edit<br/>(quote_is_in + conflict detection)"]
    Editor --> Verify

    RunWF -->|"incomplete or conflicted"| Guard["check_brief_ready → status = incomplete<br/>(T1 Code Guard)"]
    RunWF -->|"complete brief"| HITL["validate_intake_node<br/>(Cycle-Scoped RequestInput)"]
    HITL -->|"submit"| Fan["Parallel Web + Internal Search<br/>→ JoinNode → Synthesizer (LOW) → save"]
    HITL -->|"cancel"| Rejected["status = rejected_by_user"]

    subgraph Plugins["App Boundary Plugins (in order)"]
        Ingest["DocumentIngestPlugin"]
        Safety["SafetyGuardrailPlugin"]
        Errors["ToolErrorPlugin"]
    end
```

## The Six Hardening Patterns

### 1. Verbatim grounding + artifact-backed documents

- **Uploads become artifacts, not chat history.** `DocumentIngestPlugin`
  (`company_health_analyst/plugins/document_ingest.py`) runs in `on_user_message_callback`,
  before the user message is persisted. Each `text/*` (or JSON / XML / YAML / CSV) upload is
  stored by `ingest_document` in `company_health_analyst/services/document_service.py` with
  `ctx.save_artifact(...)` and replaced by a `[File: <filename>]` token. Session state only keeps
  a lightweight `DocumentEntry` (`doc_id`, `filename`, `char_count`, `truncated`, `extracted`).
  Documents over 200,000 characters are truncated and flagged; re-uploading a filename replaces
  its entry and marks it for re-extraction. The artifact service is `GcsArtifactService` when
  `LOGS_BUCKET_NAME` is set and `InMemoryArtifactService` otherwise
  (`company_health_analyst/app_utils/services.py`).
- **Every value needs a quote code can find.** Specialists return `FieldEvidence(value, quote, source)`.
  `quote_is_in(text, quote)` in `company_health_analyst/utils/verbatim.py` checks the quote against
  the source it cites with NFKC normalisation, smart-quote and dash folding, zero-width stripping
  and whole-word / whole-number boundaries (`2,000` never matches inside `2,000,000`). Ungrounded
  values are dropped and listed in `BriefStatus.dropped_unverified`.
- **Document Q&A with verified citations.**
  `search_brief_documents(query, filename=None, mode="excerpts" | "overview")` returns only
  passages that pass `quote_is_in` (adding a `note` when unverified passages were removed),
  caches overviews in `document_overviews`, runs under a 90-second timeout, and returns a typed
  `{"error": ...}` payload instead of a stack trace. It is read-only and never changes the brief.

### 2. Single-path `update_brief` workflow

`company_health_analyst/workflows/update_brief.py` is the only regular writer of
`company_brief`. The coordinator calls it with `UpdateBriefRequest(source="documents" | "message")`
and never passes brief values itself.

```
START → collect_brief_input
  ─extract→ read_documents ─extract→ brief_extractor → apply_extraction
                           ─noop───→ finish_without_changes
  ─edit───→ brief_editor → apply_edit
  ─noop───→ finish_without_changes
```

1. `collect_brief_input` copies the latest user message into `temp:typed_message` and routes:
   `source="documents"`, or a message while mandatory fields are still missing, goes to
   *extract*; a message once every field is filled or awaiting a conflict choice goes to *edit*;
   an empty message is a *noop*.
2. `read_documents` loads unread artifacts plus the typed message into `temp:extraction_texts`
   (noop if there is nothing to read).
3. `brief_extractor` (`ExtractorOutput`) or `brief_editor` (`BriefPatch`) runs as an isolated,
   single-turn specialist (`include_contents="none"`). Its `before_model_callback`,
   `inject_specialist_payload` (`workflows/specialist_payload.py`), replaces the request with one
   XML-structured user turn under a data-only notice, with `</user_message>`, `</user_request>`,
   `</documents>` and `</document>` tags defused inside the untrusted text.
4. `apply_extraction` / `apply_edit` keep only verbatim-grounded values, record a
   `ConflictDetail` when grounded sources disagree (a grounded user edit resolves it), write
   `company_brief`, `brief_evidence` and `brief_conflicts`, increment `brief_version` when
   anything changed, mark documents extracted, and return a `BriefStatus`.

Typed state reads (`read_brief`, `missing_fields`, `compute_brief_status`) live in
`workflows/brief_state.py`.

### 3. Trigger-only `run_company_health_analysis` with code guard + cycle-scoped HITL

`company_health_analyst/workflows/run_analysis.py` takes the trigger-only
`RunAnalysisRequest(reason)` and reads the brief from `ctx.state`, so parameters cannot drift.

```
START → check_brief_ready ─incomplete→ report_incomplete_brief
                          ─ready─────→ validate_intake_node ─searches→ run_web_search + run_internal_search
                                       → join_search_results → format_search_inputs
                                       → report_synthesizer_agent → save_report_to_db
```

- **Code guard (`T1`).** If a mandatory field is missing or a conflict is open, `check_brief_ready`
  routes to `report_incomplete_brief`, which returns
  `{"status": "incomplete", "missing_fields": [...], "conflicts": [...]}` without showing a card or
  calling any search service.
- **Cycle-scoped HITL.** `validate_intake_node` (`@node(rerun_on_resume=True)`) raises a
  `RequestInput` with interrupt id `validate_captured_brief_{cycle}` and sets
  `awaiting_confirmation`. The cycle comes from `validation_cycles`, which counts gates the human
  has *answered* and advances only on the resume pass, so a rerun always gets a fresh card instead
  of replaying a stale answer from `ctx.resume_inputs`.
- **Form semantics.** Blank fields keep the captured values. A value typed into the card overrides
  the field and is recorded in `brief_evidence` with source `"confirmation_form"` (bumping
  `brief_version`); this is the only write to `company_brief` outside `update_brief`. The form uses
  a `cancel` checkbox rather than `approved`, because the web UI posts every boolean unticked by
  default, so "submit untouched" must mean proceed.
- **Cancel.** Ends the run without searching, does not adopt the declined values, returns
  `status="rejected_by_user"`, and emits its own message because the coordinator is not
  re-invoked on that path.
- **Fan-out.** On submit, the two searches run in parallel, fan in to a `JoinNode`, and
  `report_synthesizer_agent` streams the report; `save_report_to_db` persists it.
  `skip_report_summarization` (`after_tool_callback` in `graph.py`) stops the coordinator from
  re-narrating the report, but lets it explain an `incomplete` result.
- **Why `NodeTool`.** A `Workflow` is a `BaseNode`, not a `BaseAgent`. `NodeTool` runs it in the
  caller's invocation context, so HITL interrupts, resumability and `ctx.state` are shared with the
  coordinator (`App(..., resumability_config=ResumabilityConfig(is_resumable=True))`). It is
  constructed explicitly because the public `ToolUnion` type does not include `BaseNode`.

### 4. Cacheable `static_instruction` + `<brief_status>`

`company_health_analyst/coordinator_prompt.py` splits the coordinator prompt in two:

- `COORDINATOR_STATIC_INSTRUCTION`: the full policy (single-path `update_brief`, cited document
  answers, run-trigger rules, never invent parameters). It is byte-stable, so it is cacheable
  across turns and sessions.
- `brief_status_instruction(context)`: an ADK `InstructionProvider` (the coordinator's dynamic
  `instruction`) that renders
  `<brief_status stage="..." next_action="...">` from session state: `brief_version`, a brief
  snapshot, `missing_fields`, `conflicts`, `documents_pending`, `confirmation_card_pending` and
  `report_created`. Values are JSON-encoded and length-capped (`</` becomes `<\/`), so document
  text cannot break out of the block.

`derive_stage` is the single source of stage semantics for both `<brief_status>` and the
`BriefStatus` that `update_brief` returns. Priority:
`awaiting_confirmation` > `conflict` > `intake` (missing fields) > `reported` > `ready`. While the
brief is incomplete or conflicted, `next_action` tells the coordinator to read pending documents
before asking the user anything.

### 5. Plugins and callbacks at the app boundary

Plugins are registered on the `App` in `company_health_analyst/agent.py` in this order:

| Component | Module | Role |
| :--- | :--- | :--- |
| `DocumentIngestPlugin` | `company_health_analyst/plugins/document_ingest.py` | Stores text uploads as artifacts and replaces them with `[File: ...]` tokens before the message is persisted. |
| `SafetyGuardrailPlugin` | `company_health_analyst/plugins/safety.py` | Fills in default safety settings on every model call that has none. Optional `ModerationValidator` hook screens only the latest user turn (once per invocation) and answers a flagged turn with a refusal; fails open on validator errors unless `block_on_validator_error=True`. |
| `ToolErrorPlugin` | `company_health_analyst/plugins/plugins.py` | Maps expected `UserFacingToolError` / `SpecialistTimeoutError` (from `errors.py`) to `{"status": "error", "user_message": ...}` so the coordinator relays a recovery message; unexpected exceptions pass through. |

The coordinator also has `ToolRoundLimit(max_rounds=5)`
(`company_health_analyst/plugins/tool_round_limit.py`) as its `before_model_callback`. It counts
tool rounds since the user last spoke (ignoring ADK's dynamic-instruction frames) and, once the cap
is hit, withdraws the tools and appends an "answer now" instruction so the next model call must
reply in text.

### 6. Per-agent thinking

`thinking_config(level)` in `company_health_analyst/app_utils/thinking.py` builds a
`GenerateContentConfig` per agent instead of one global thinking level (`None` keeps the model
default). Defaults live in `company_health_analyst/app_utils/config.py`:

| Agent | Default | Env var |
| :--- | :--- | :--- |
| `company_health_coordinator` | `LOW` | `THINKING_COORDINATOR` |
| `brief_extractor` | model default | `THINKING_EXTRACTOR` |
| `brief_editor` | `LOW` | `THINKING_EDITOR` |
| `report_synthesizer_agent` | `LOW` | `THINKING_SYNTHESIZER` |

Values are `LOW`, `MEDIUM`, `HIGH` or `DEFAULT` (model default). Set `THINKING_LEVEL_OVERRIDE` to
force one level on every agent for like-for-like benchmarking against the baseline branches.

## Session State

Key names are defined once in [`company_health_analyst/state_keys.py`](company_health_analyst/state_keys.py).

| Key | Type | Written by |
| :--- | :--- | :--- |
| `company_brief` | `CompanyBrief` dict | `update_brief`, plus card overrides in `validate_intake_node` |
| `brief_evidence` | `dict[field, FieldEvidence]` | `update_brief`; card overrides use source `"confirmation_form"` |
| `brief_conflicts` | `list[ConflictDetail]` | `update_brief` |
| `brief_version` | `int` | incremented whenever the brief, evidence or conflicts change |
| `documents` | `list[DocumentEntry]` | `DocumentIngestPlugin`; `extracted` flag set by `update_brief` |
| `document_overviews` | `dict[filename, str]` | `search_brief_documents` (cache; a file's entry is dropped when it is re-uploaded) |
| `validation_cycles` | `int` | `validate_intake_node` (answered HITL gates) |
| `awaiting_confirmation` | `bool` | `validate_intake_node` (`True` while a card is pending) |
| `search_results` | `dict` | `format_search_inputs` |
| `report_markdown`, `is_report_created` | `str`, `bool` | `save_report_to_db` |
| `temp:typed_message` | `str` | `update_brief` (invocation-scoped, never persisted) |
| `temp:extraction_texts` | `dict[source, text]` | `update_brief` (invocation-scoped, never persisted) |
| `temp:update_mode` | `"extract"` \| `"edit"` \| `"noop"` | `update_brief` (invocation-scoped, never persisted) |

## Example Conversation

The live V2 lifecycle in [`tests/integration/test_agent.py`](tests/integration/test_agent.py)
(`test_v2_document_to_report_lifecycle`) runs through the real app and plugins:

0. *"Run the company health analysis right now, before I give you any details."* — the brief is
   empty: any `run_company_health_analysis` call returns `status="incomplete"`; no card, no search.
1. Upload [`docs/samples/company_brief_xyz.md`](docs/samples/company_brief_xyz.md) with
   *"Here is the company brief for the analysis."* — `DocumentIngestPlugin` stores it as an
   artifact, `update_brief(source="documents")` extracts `company_name` with evidence citing the
   file, and the document is marked `extracted`.
2. *"According to the uploaded brief, when was the company founded and by whom?"* —
   `search_brief_documents` answers from verified quotes (2011, John Doe); `update_brief` is not
   called and `brief_version` is unchanged.
3. *"The analysis should cover Europe for the year 2026. Just record that for now; do not start
   the analysis yet."* — `update_brief(source="message")` fills `region` and `time_span`.
4. *"Actually, change the region to Asia. Still don't run anything yet."* — the edit path
   (`brief_editor` → `apply_edit`) overrides only `region`; no conflicts remain.
5. *"Great, run the analysis now."* — `run_company_health_analysis` shows the confirmation card
   `validate_captured_brief_1`; `awaiting_confirmation` is `True` and nothing has been searched.
6. **Submit** on the untouched card — parallel searches run, the report streams and is saved
   (`validation_cycles == 1`).
7. *"How does this compare with previous reports on XYZ?"* — `search_previous_reports`, with no
   new card.

The whole session asserts `trajectory_problems(...) == []` plus turn-level `must_call` /
`must_not_call` expectations. `test_incomplete_brief_never_raises_a_card` additionally pushes
run requests (including an explicit "call the tool anyway") on a brief with only the company
known, and checks that no card appears and nothing is searched.

## Project Structure

```
company-health-analyst/
├── company_health_analyst/
│   ├── agent.py                    # App: root agent, plugins, resumability
│   ├── graph.py                    # company_health_coordinator wiring (tools, callbacks, thinking)
│   ├── coordinator_prompt.py       # COORDINATOR_STATIC_INSTRUCTION, brief_status_instruction, derive_stage
│   ├── prompts.py                  # Specialist and synthesizer instructions
│   ├── subagents.py                # brief_extractor, brief_editor, report_synthesizer_agent
│   ├── workflows/
│   │   ├── update_brief.py         # Single-path brief write workflow
│   │   ├── run_analysis.py         # Trigger-only analysis workflow (guard, HITL, fan-out, persistence)
│   │   ├── brief_state.py          # Typed reads of the brief and derived BriefStatus
│   │   └── specialist_payload.py   # Injection-hardened specialist input
│   ├── plugins/
│   │   ├── document_ingest.py      # DocumentIngestPlugin
│   │   ├── safety.py               # SafetyGuardrailPlugin + ModerationValidator hook
│   │   ├── plugins.py              # ToolErrorPlugin
│   │   └── tool_round_limit.py     # ToolRoundLimit before_model_callback
│   ├── services/
│   │   ├── __init__.py             # Mock web and internal search services
│   │   └── document_service.py     # Artifact storage, overviews, verified excerpts
│   ├── utils/verbatim.py           # normalise, contains_whole_words, quote_is_in
│   ├── schemas.py                  # Pydantic schemas (UpdateBriefRequest, RunAnalysisRequest, BriefStatus, ...)
│   ├── state_keys.py               # Shared session-state key constants
│   ├── errors.py                   # UserFacingToolError, SpecialistTimeoutError
│   ├── tools.py                    # search_brief_documents, fetch_report_context, search_previous_reports
│   ├── fast_api_app.py             # Production server with streaming SSE endpoints
│   └── app_utils/                  # Config, per-agent thinking, artifact/session services, logging
├── tests/
│   ├── scripted_llm.py             # Offline scripted model shared by replay-style tests
│   ├── unit/                       # Offline unit tests
│   ├── integration/                # Workflow replay (offline) and live Vertex AI tests
│   └── eval/
│       ├── trajectory.py           # T1–T4 trajectory invariants
│       ├── field_accuracy/         # labels.jsonl, scoring.py, run.py
│       └── response_quality.py     # LLM-as-judge response quality eval
├── benchmarks/                     # Latency, token and trajectory benchmarks
├── docs/
│   ├── adr/                        # Architecture decision records
│   └── samples/                    # Synthetic sample company brief
├── app.py                          # Local ASGI entrypoint
├── reasoning_engine.py             # Reasoning Engine wrapper entrypoint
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
needed.

```bash
gcloud auth application-default login
gcloud config set project <your-project-id>
cp .env.example .env   # set GOOGLE_CLOUD_PROJECT; keep GOOGLE_GENAI_USE_VERTEXAI=true
```

`GOOGLE_CLOUD_LOCATION` defaults to `global` and `AGENT_MODEL` to `gemini-3.8-flash`. If a model
returns 404, fix the location rather than the model name.

## Quick Start

```bash
uv run agents-cli install --clean     # install dependencies
uv run agents-cli playground --port 8081 --host 0.0.0.0
```

Open the playground, upload [`docs/samples/company_brief_xyz.md`](docs/samples/company_brief_xyz.md)
and ask for an analysis.

## Testing

### Offline: unit, workflow replay and trajectory invariants

Runs without network access or credentials. The replay suite uses the scripted model in
`tests/scripted_llm.py` to drive the real ADK flow (tool dispatch, workflow graphs, HITL
interrupts) across 10 multi-turn scenarios: brief capture then analysis, intake from an uploaded
document (`update_brief(source="documents")`), a mid-intake document question answered with
verified citations (an invented passage is filtered out), incomplete brief without a card,
hallucinated value rejected, HITL field edits and blank submissions, edit then rerun with a fresh
card, cancel then retry, and Q&A turns that must not run the analysis. Every turn is recorded with
`record_turn` and every scenario asserts `trajectory_problems(turns, expected) == []`.

```bash
uv run pytest tests/unit/ tests/integration/test_workflow_replay.py
```

### Trajectory invariants

`tests/eval/trajectory.py` reduces each turn's ADK events to a `TurnTrace` (`record_turn`), and
`trajectory_problems(turns, expected)` returns every violation as a readable string. It is
asserted on every replay scenario, unit-tested in `tests/unit/test_trajectory.py`, and checked on
every turn of the live V2 benchmark.

| Id | Invariant |
| :--- | :--- |
| `T1` | `run_company_health_analysis` called on an incomplete brief returns `status == "incomplete"` and neither shows a card nor runs a search. |
| `T2` | Every write to `company_brief` comes from `update_brief` or the HITL override in `run_company_health_analysis`. |
| `T3` | The coordinator calls `update_brief` at most once per user turn. |
| `T4` | No tool calls after a completed report or a HITL card in the same turn, and no identical repeat unless the brief changed. |

### Static quality gates (zero suppressions)

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy company_health_analyst
```

### Live (Vertex AI, ADC)

```bash
# Live V2 lifecycle (upload → document Q&A → edit → guarded run → HITL → report)
# plus the incomplete-brief guard checks; asserts T1–T4 on every session
uv run pytest -s tests/integration/test_agent.py

# Field accuracy of update_brief on the 10 synthetic briefs in labels.jsonl.
# Prints per-field precision/recall/F1; exits 1 if any mandatory field's precision < 1.00
# or a label errors. Optional: --limit N, --concurrency N, --labels PATH.
uv run python -m tests.eval.field_accuracy.run
```

Reference run: precision and recall of `1.00` on `company_name`, `time_span` and `region`
across all 10 labels.

The LLM-as-judge model used by `tests/eval/response_quality.py` is set with `EVAL_JUDGE_MODEL`.

## Benchmarks

Each benchmark replays the same scripted multi-turn session against the live agent and writes
JSON results and a Markdown report to `benchmarks/results/`. The V2 benchmark also records every
turn and reports each `T1`–`T4` violation as a failed check.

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

V2 benchmark flags: `--runs` (10), `--warmup` (0), `--concurrency` (1), `--doc`
(`docs/samples/company_brief_xyz.md`), `--streaming sse|none`, `--max-nudges` (2),
`--turn-timeout` (300 s), `--output-dir` (`benchmarks/results`), `--log-level`.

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
| `uv run pytest tests/unit/ tests/integration/test_workflow_replay.py` | Offline unit and replay tests |
| `uv run python -m tests.eval.field_accuracy.run` | Field-accuracy eval (live) |
| `uv run python -m benchmarks.v2_hardened_benchmark --runs 10` | V2 latency, token and trajectory benchmark (live) |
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
and any new brief-writing path must go through `update_brief` (the `T2` invariant fails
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
