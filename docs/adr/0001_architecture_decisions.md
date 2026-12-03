# ADR 0001: Pre-Design Architecture Decisions for `company-health-analyst`

| | |
| :--- | :--- |
| **Status** | Accepted |
| **Scope** | `main` (Hardened V2: Coordinator + Workflow-as-Tool) |
| **Framework** | Google Agent Development Kit (ADK) 2.x, Gemini on Vertex AI |
| **Supersedes** | Nothing (first ADR). Earlier topologies are preserved on branches, see below. |

## Context

`company-health-analyst` is a reference template for building production agents with ADK 2.x.
A user describes a target company (in chat or by uploading a brief), the agent captures three
mandatory parameters (`company_name`, `time_span`, `region`), a human confirms them, and a
deterministic workflow runs parallel web and internal searches and synthesizes a Markdown
company health report. After the report the user can ask follow-up questions or edit a
parameter and rerun.

The repository keeps three branches so that teams can compare topologies on the same use case:

| Branch | Architecture | Purpose |
| :--- | :--- | :--- |
| `main` | **Hardened V2: Coordinator + Workflow-as-Tool** | Production reference template implementing the V2 hardening patterns, `T1`–`T4` trajectory invariants and field-accuracy evals. |
| `topology/workflow-as-root` | **Topology C: Workflow-as-Root** | Preserved 10-run benchmark baseline (typed intent router + task-mode intake; `28.5K` average tokens per session). |
| `feature/workflow-as-tool` | **Topology D: Unhardened Workflow-as-Tool** | Preserved 10-run benchmark baseline (uniform `MEDIUM` thinking, brief values passed as direct tool arguments; `81.1s` median session latency). |

Before writing V2 code we answered a fixed 9-question pre-design checklist. Each answer below is
the decision the code on `main` implements. Clone this file and answer the same nine questions
for your own agent before you pick a topology.

## Decision

### Q1. Who is the user, and is the interaction a chat or a task?

**Answer: an analyst in an open-ended chat that contains one bounded task.**

- The user greets the agent, asks capability questions, uploads or pastes a company brief,
  asks questions about the uploaded documents, corrects parameters, approves a run, then asks
  comparative questions about the report. Turns are unpredictable in order and intent.
- Inside that chat sits one well-defined task: *produce a report for a confirmed brief*. The task
  has a fixed sequence (confirm → search → join → synthesize → persist) and must be repeatable.
- Consequence: the conversation is owned by an LLM (`Agent(mode="chat")`); the task is owned by
  code (a `Workflow`). Neither is forced to do the other's job.

### Q2. What is the root topology, and why?

**Answer: a coordinator `LlmAgent` at the root, with workflows attached as tools
(Workflow-as-Tool).**

| Option | Verdict |
| :--- | :--- |
| Workflow-as-Root (Topology C) | Rejected for `main`. Every turn enters the graph, so the graph needs an ingress router, an intent classifier, a task-mode intake agent and a separate Q&A agent. Cheapest in tokens (`28.5K` average), but every new conversational behaviour means new routing edges. |
| Workflow-as-Tool, unhardened (Topology D) | Kept as a baseline. Simple and flexible, but the coordinator passed brief values as tool arguments (so it could invent or drift them), used `MEDIUM` thinking everywhere (`81.1s` median latency), and had no code-level guard against premature runs. |
| **Workflow-as-Tool, hardened (V2)** | **Chosen.** The coordinator's tool choice replaces the router. Hardening moves every correctness-critical decision out of the prompt and into code. |

- The coordinator is `company_health_coordinator`. Its tools are
  `search_brief_documents`, `update_brief`, `run_company_health_analysis`,
  `fetch_report_context` and `search_previous_reports`.
- Workflows are attached with `NodeTool`, which runs the graph in the **caller's** invocation
  context. HITL interrupts, resumability and `ctx.state` are therefore shared with the
  coordinator; a nested runner would create a detached session and break all three.

### Q3. Where is the single write path for state?

**Answer: the `company_brief` state key has exactly one writer, the `update_brief` workflow
(plus the explicit human override on the HITL card inside `run_company_health_analysis`).**

- `update_brief` takes `UpdateBriefRequest(source: "documents" | "message")`. The coordinator
  says **where** new information lives; it never passes `company_name`, `time_span` or `region`
  as arguments.
- `run_company_health_analysis` takes the trigger-only `RunAnalysisRequest(reason)` and reads
  the brief from `ctx.state`. Parameters cannot drift between what the user confirmed and what
  the searches use.
- Every accepted mutation increments `brief_version`. Shared key names live in
  `company_health_analyst/state_keys.py`; no module invents string keys.
- Verified by trajectory invariant **T2** (every write to `company_brief` comes from
  `update_brief` or the HITL override) and **T3** (`update_brief` at most once per user turn).

### Q4. What is deterministic code, and what is an LLM?

**Answer: LLMs read and write natural language; code decides, validates, routes and persists.**

| Concern | Owner |
| :--- | :--- |
| Choosing which tool to call this turn, answering questions, phrasing replies | LLM (`company_health_coordinator`) |
| Extracting candidate values + quotes from documents / messages | LLM (`brief_extractor`, `brief_editor`; isolated, single-turn, structured output) |
| Writing the report | LLM (`report_synthesizer_agent`) |
| Routing extract vs. edit inside `update_brief` | Code (`collect_brief_input`) |
| Accepting or rejecting an extracted value | Code (`quote_is_in` verbatim check) |
| Detecting conflicts between sources | Code (`apply_extraction` / `apply_and_validate`) |
| Computing `<brief_status>` (stage, missing fields, conflicts, pending documents) | Code (`brief_status_instruction`) |
| Refusing to run on an incomplete or conflicted brief | Code (entry guard in `run_company_health_analysis`) |
| HITL gate, parallel fan-out, join, persistence | Code (workflow nodes) |
| Capping tool loops, mapping errors, screening input | Code (callbacks and plugins) |

### Q5. What is the grounding and evidence policy?

**Answer: every mandatory field must be backed by a verbatim quote that code can find in the
source text; anything else is dropped.**

- Specialists return `FieldEvidence(value, quote, source)`. `apply_extraction` checks each quote
  with `quote_is_in(source_text, quote)` from `company_health_analyst/utils/verbatim.py`
  (NFKC normalisation, smart-quote and dash folding, zero-width stripping, whole-word and
  whole-number boundaries, so `2,000` never matches inside `2,000,000`).
- Ungrounded values are discarded and reported in `BriefStatus.dropped_unverified`. Two grounded
  sources that disagree produce a `ConflictDetail` instead of a silent overwrite.
- Uploaded documents are stored in the ADK artifact service (`GcsArtifactService` when
  `LOGS_BUCKET_NAME` is set, `InMemoryArtifactService` locally) by
  `company_health_analyst/services/document_service.py`. Chat history only carries a
  `[File: <filename>]` reference and session state only carries a lightweight `DocumentEntry`.
- Document Q&A goes through `search_brief_documents(mode="excerpts" | "overview")`; returned
  passages pass the same `quote_is_in` filter, and unverified passages are removed with an
  explicit note so the coordinator never cites text that is not in the file.

### Q6. Where are the human-in-the-loop gates, and how does the agent resume?

**Answer: one confirmation gate per analysis run, with a cycle-scoped interrupt id.**

- `validate_intake_node` returns a `RequestInput` with interrupt id
  `validate_captured_brief_{cycle}`. The cycle comes from `validation_cycles`, which counts
  gates the human has **answered** (approved or cancelled) and is advanced only on the resume
  pass. A rerun therefore always gets a fresh card instead of replaying a stale answer from
  `ctx.resume_inputs`.
- The node is declared with `rerun_on_resume=True` so it can merge form overrides, honour
  `cancel` and choose whether to route to the searches.
- The form uses a `cancel` checkbox rather than an `approved` flag because web forms post every
  boolean as unticked by default; "submit untouched" must mean proceed.
- **No card is ever shown for an incomplete brief**: the entry guard returns
  `{"status": "incomplete", "missing_fields": [...], "conflicts": [...]}` before the gate, so the
  coordinator asks for what is missing instead (invariant **T1**).
- Because `NodeTool` shares the caller's context, the interrupt propagates out of the tool call
  and the same invocation resumes when the user submits.

### Q7. What is each agent's thinking, latency and token budget?

**Answer: thinking is set per agent, defaulting low everywhere except extraction.**

| Agent | Thinking | Rationale |
| :--- | :--- | :--- |
| `company_health_coordinator` | `LOW` | Tool choice and short replies; on the critical path of every turn. |
| `brief_extractor` | Model default (`None`) | Multi-page extraction precision matters more than latency here. |
| `brief_editor` | `LOW` | Small targeted patches on an existing brief. |
| `report_synthesizer_agent` | `LOW` | Structured inputs are already gathered by code. |

- Levels are env-overridable; `THINKING_LEVEL_OVERRIDE` forces one level everywhere for
  like-for-like benchmarking against the baselines.
- Token budget: the coordinator's policy is a cacheable `static_instruction` rendered once at
  import; only the short `<brief_status>` block changes per turn, so most of the prompt prefix is
  served from the context cache.
- `ToolRoundLimit(max_rounds=5)` caps consecutive tool rounds per user turn, withdrawing tools
  and forcing an answer when the cap is reached.
- Specialist calls run under explicit timeouts and raise `SpecialistTimeoutError` instead of
  hanging the turn.

### Q8. How is untrusted input handled, and where are the error boundaries?

**Answer: all user-supplied text is treated as data, never as instructions, and every tool has a
typed error boundary.**

- Typed messages and extraction payloads live only in `temp:` state keys
  (`temp:typed_message`, `temp:extraction_texts`), which are invocation-scoped and never persisted
  to the session store.
- `read_documents` defuses closing tags (`</user_message>`, `</documents>`, `</user_request>`) and
  wraps untrusted text in an explicit data-only notice before it reaches a specialist.
- `<brief_status>` values are JSON-escaped and length-capped (`</` becomes `<\/`) so text from a
  document cannot break out of the status block.
- `SafetyGuardrailPlugin` (`plugins/safety.py`) applies safety settings and exposes a pluggable
  moderation hook that screens only the latest user turn.
- `ToolErrorPlugin` (`plugins/plugins.py`) maps expected `UserFacingToolError` and
  `SpecialistTimeoutError` to `{"status": "error", "user_message": ...}` so the coordinator relays
  a recovery message. Unexpected exceptions are not swallowed.
- Tools return `{"error": ...}` payloads rather than raw stack traces, so internals never leak
  into model prompts.

### Q9. How is the agent evaluated?

**Answer: three offline layers that run in CI, plus live checks against Vertex AI.**

1. **Unit tests** (`tests/unit/`): every node, plugin, prompt renderer and the verbatim matcher in
   isolation, fully offline.
2. **Workflow replay + trajectory invariants** (`tests/integration/test_workflow_replay.py`,
   `tests/eval/trajectory.py`): a scripted fake model drives the real ADK flow end to end across
   multi-turn scenarios (intake from an uploaded document, document Q&A with citations,
   hallucinated quote rejected, HITL edit and cancel, parameter edit and rerun). Each scenario
   asserts `trajectory_problems(turns, expected) == []`:
   - **T1**: `run_company_health_analysis` never runs the analysis while the brief is incomplete.
   - **T2**: every write to `company_brief` originates from `update_brief` or the HITL override.
   - **T3**: `update_brief` is called at most once per user turn.
   - **T4**: no redundant tool calls follow a completed report or terminal action in the same turn.
   - Scenario-level `must_call` / `must_not_call` expectations.
3. **Field accuracy** (`tests/eval/field_accuracy/`): `update_brief` runs against 10 synthetic
   labelled briefs (clean, missing fields that must stay `null`, conflicting timeframes, messy
   typography, ambiguous geographies) and reports per-field precision / recall / F1. The run
   fails if mandatory-field precision is below `1.00`.
4. **Live checks** (ADC, not in default CI): the 10-turn conversational scenario in
   `tests/integration/test_agent.py`, the LLM-as-judge response-quality eval, and the optional
   10-run benchmark in `benchmarks/v2_hardened_benchmark.py` for comparison with the two
   baseline branches.

## Consequences

**Positive**

- Correctness-critical rules (no premature run, single writer, grounded values) are enforced by
  code and checked by trajectory invariants, so prompt edits cannot silently break them.
- The coordinator cannot invent or drift parameters: it has no tool argument to put them in.
- Lower latency and cost than Topology D from per-agent thinking and a cacheable static prompt.
- New conversational behaviour needs a prompt or tool change, not new graph routing.
- Uploaded documents stay out of chat history, keeping per-turn prompts small.

**Negative / trade-offs**

- More moving parts than either baseline: two workflows, two specialists, plugins and a status
  renderer. Each needs its own unit tests.
- The coordinator still decides *when* to call tools; the code guards bound the damage of a
  wrong choice but cannot make the choice for it. Trajectory evals are the safety net.
- Strict verbatim grounding rejects correct-but-paraphrased values; users are asked to clarify
  rather than having the agent guess.
- `NodeTool` construction is explicit because the public `ToolUnion` type does not include
  `BaseNode`; this is revisited when ADK widens the type.

**Follow-ups**

- Replace the moderation hook's default validator with a managed screening service if the
  deployment requires it.
- Re-run `benchmarks/v2_hardened_benchmark.py` after each ADK minor upgrade and record results
  next to the baseline branches.
