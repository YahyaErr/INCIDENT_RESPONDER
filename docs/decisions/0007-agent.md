# 0007: The incident-response agent (Phase 5)

Status: in progress (Part A accepted). Numbered 0007 because 0005 is the chaos injector.

## Context
Phase 4 built the safety layer: a read gateway, an action executor with human-signed one-time
tokens, and a locked-down responder container. Phase 5 puts an LLM agent in that container. The
model decides what to look at and what to propose; code controls the order of steps, the limits,
the safety checks and the verification.

## Part A: infrastructure, incident store, graph skeleton

### Pinned versions (checked against PyPI on 2026-12-12)
| Package | Version | Why |
|---|---|---|
| langgraph | 1.3.3 | StateGraph, conditional edges, `interrupt()` / `Command(resume=)`, checkpointers |
| langgraph-prebuilt | 1.1.3 (via langgraph) | `ToolNode` (Part C) |
| langgraph-checkpoint | 4.3.2 (via langgraph) | checkpoint interfaces, serializer |
| langgraph-checkpoint-postgres | 3.3.0 | `AsyncPostgresSaver` on ops-db |
| langchain-core | 1.9.4 | tools, messages, callbacks, the chat model interface |
| langchain-google-genai | 4.6.0 | `ChatGoogleGenerativeAI` (uses the google-genai 3.9.0 SDK) |
| psycopg[binary] | 3.3.10 (+ psycopg-pool 3.3.4) | required by the checkpointer; also used by the incident store, so one driver. The binary wheel bundles libpq (host, CI and the Alpine image need no system package; approved). |

The `langchain` package (prebuilt `create_agent`) is not installed; Part C decides the inner loop.
LangSmith tracing is off (`LANGCHAIN_TRACING_V2=false`); `langsmith` is installed only because
langchain-core depends on it. Turning it on would also need its host allowed in the egress proxy.

### Why LangGraph, and why every edge is a conditional edge
LangGraph gives a typed state, durable checkpoints per thread, and a first-class pause
(`interrupt()`) that survives a process restart: exactly what "wait for a human, possibly for
15 minutes, possibly across a crash" needs. Every transition, including the one out of START, is
a conditional edge whose routing function reads only the state (`agent/routing.py`); the graph
is built from that table (`edges(mode)`), so the diagram (`make graph`, Part E) and the tests
see exactly what runs. The model fills in state fields (hypotheses, plan); it never names the
next node. Limits live in code: confirm rounds 2 (top two confidences within 0.2), guard
retries 2, fix attempts 2.

Routing decisions worth knowing:
- `plan` with outcome `escalate_only`, or with no actions, goes to `escalate` (never to the guard).
- A human rejection or an approval timeout goes to `escalate` (not back to planning): a person
  said no, so the agent stops and hands over with the reason.
- An execution failure goes to `escalate`. A fix that executed but did not verify goes back to
  `root_cause` (single mode: `single`), at most 2 fix attempts.
- `escalate` always continues to `postmortem`, and `postmortem` ends the graph.

### Checkpointer vs our event store
Two stores, one database (ops-db), different jobs:
- LangGraph checkpoints (`AsyncPostgresSaver.setup()` tables) are the graph's resumable state.
  thread_id = incident_id. On startup `recover()` resumes every open incident: a pending
  interrupt keeps waiting; a thread with `next` nodes continues from its last checkpoint; an
  incident with no checkpoint starts over.
- Our tables (`agent/migrations/0001_incidents.sql`) are the human-readable record: `incidents`,
  `events` (append-only: triggers refuse UPDATE, DELETE and TRUNCATE; seq per incident assigned
  under an advisory lock), `proposals` (pending -> approved | rejected | timeout, once). The
  timeline, the postmortem and `make incident` read events, never checkpoints.

A node that resumes after `interrupt()` runs again from its first line, so `await_approval`
creates its proposal with a deterministic id (`<incident>-p<attempt>`) and `on conflict do
nothing`, and writes `proposal_created` only when the row is new. Approval tokens travel in the
resume payload and the graph state (so in a checkpoint) until execute clears them; events record
only how many tokens were given. If the orchestrator dies between a decision and the resume, the
tokens are gone: `recover()` resumes that incident as a timeout (escalate) rather than storing
tokens.

### Orchestrator
FastAPI in the responder container (`agent/main.py`), one worker: all graph runs go through one
queue, so a thread never runs twice at once. Alert intake: Alertmanager -> read-gateway
`/hooks/alerts` (obs subnet only) -> `responder:8000/alerts`; alert-sink is removed.
- Correlation: an alert sharing a service with an incident that is not closed and was created in
  the last 15 minutes is attached (event `alert_received`, `correlated: true`). Repeated
  notifications (same fingerprint and startsAt) are duplicates. `resolved` notifications become
  `alert_resolved` on the incident that recorded the alert.
- info alerts (ServiceRestarted, fired by every deploy) never open an incident; they are attached
  if they match one. t0 = the earliest non-info startsAt.
- One incident at a time: an unrelated alert while one is open creates a `queued` incident
  (event `incident_queued`); it starts when the open one closes.
- Approval: `await_approval` writes the proposal and calls `interrupt()`. `POST
  /proposals/{id}/decision` (approve: exactly one token per action; reject: a reason) decides the
  proposal once and resumes the thread with `Command(resume=...)`. A background task resumes
  pending proposals older than `APPROVAL_TIMEOUT_MIN` (15) as `timeout`.

### Networks: why an approval gateway, and the egress proxy
Publishing the orchestrator on 127.0.0.1 would put the responder on a non-internal edge network,
and an edge network gives the container a direct route to the internet, bypassing the egress
proxy. So a separate `approval-gateway` (the read gateway's pinned nginx image) publishes
127.0.0.1:8095 and forwards only the proposal routes (and read-only incident routes) over an
internal `approval` network. The responder joins `responder`, `ops`, `egress` and `approval`,
all internal, all with `inhibit_ipv4` (no host address).

Egress proxy: tinyproxy 1.11.3 from Alpine 3.24 in our own image, chosen over squid for size and
a configuration of a dozen lines. `FilterDefaultDeny` + `FilterURLs` + the single rule
`^generativelanguage\.googleapis\.com:443$`: CONNECT to the Gemini API host on 443 is the only
request it forwards (plain HTTP to the same host, another port, or a look-alike suffix: 403;
checked from inside the responder). The host name is the google-genai SDK's default base URL
(`_api_client.py`); the SDK's HTTP client honours `HTTPS_PROXY` (`trust_env=True`).

ops-db: the app database's image, its own volume and network; role `agent` (owner of database
`ops`, not a superuser) from `OPS_SUBNET` only. Never the app database: an incident (connection
exhaustion) can make that one unusable exactly when the agent needs to write.

### Trade-offs and limits (Part A)
- One worker and one incident at a time: simple and safe; a second unrelated incident waits.
- Correlation is by service name only; an alert on `postgres` does not join an `orders`
  incident. Good enough for v1; Phase 7 can widen it.
- A graph run that raises (a bug, ops-db down) records an `error` event and leaves the incident
  open (a person looks); a restart resumes it from the last checkpoint.
- The responder image grew from 74 MB to 266 MB (the Gemini SDK and its dependencies).
- `/alerts` has no token: only read-gateway (obs subnet) and the executor share a network path
  to it. The proposal API has no token either: only the host can reach 127.0.0.1:8095, and an
  approval is worthless without the private key's signatures, which the executor verifies.

## Part B: read tools

### Shape of a tool
- `@tool(name, args_schema=..., response_format="content_and_artifact")`, built per stage by
  `tools_for(stage, ctx)` from a fixed table (`agent/tools/registry.py`). Tool sets are decided in
  code when the stage is built; nothing a tool returns can add a tool or widen what the guard
  allows (the guard reads policy.yaml from disk in Part D).
- Arguments: pydantic models with enums (services, runbooks, actions, named signals) and bounded
  windows. `extra="forbid"` when validating; `additionalProperties` is left out of the schema
  sent to the model (Gemini does not support it). Free-form executor parameters travel as a JSON
  string (`params_json`): Gemini function declarations want object properties declared.
- Invalid arguments, gateway 4xx/5xx, timeouts and unexpected shapes all come back as
  `error: ...` results (no evidence id). The model can correct itself; the graph never sees an
  exception from a tool.

### Summaries in code, not raw data
The model never gets raw series or raw log lines: Prometheus series become last/min/max/mean, a
least-squares trend, and the single change point that best splits the series in two (smallest
total squared error, reported only when it removes at least half the variance and moves the
level by 20%). Error lines are grouped into signatures (service, exception type, message with
numbers and ids replaced, last stack frame) with counts, first/last seen, versions and an example
trace id. Reasons: the 1500-character limit, fewer tokens, and the model reasons over the same
numbers a person would see in the summary. `compare_windows` compares the last N minutes with N
minutes ending 5 minutes before t0, so the incident's own ramp is not in the baseline.

### Evidence ids
Assigned in code on success only (E1, E2, ...), under a lock so parallel tool calls in one
model step get distinct ids; a stage's context is seeded from the evidence already in the state,
so ids continue across stages and survive a restart. Root cause (Part C) and the postmortem
(Part E) may only cite ids that exist.

### Untrusted output
Log lines, label values, session queries and change messages are data someone else wrote. Each
result is redacted (JWTs, bearer tokens, API keys, `password=`/`token=` values, URL credentials,
emails, private keys, hashes of 40+ hex characters; 32-hex trace ids stay) and wrapped in
`<tool_output ...>` with any `</tool_output` inside rewritten, so the data cannot end the block.
The prompts (Part C) say that what is inside is data, never instructions.

### Fixtures
Recorded from the live stack during a real incident (`make record-tool-fixtures`), replayed with
`httpx.MockTransport`, compared output for output. The recorder runs in a one-off container from
the responder image on the responder network (read-only, no capabilities): the same network path
as the agent, nothing new reachable. `check-no-leaks` now also scans the tool code, prompts and
fixtures, the text the model will read.

### Trade-offs (Part B)
- Signatures read at most 2000 error lines per call; counts beyond that are lower bounds (said
  in the summary).
- A runbook longer than 1300 characters comes in parts (`part=2`); the model has to ask.
- `compare_windows` without a known t0 uses the hour before now as the baseline (said in the
  summary).

## Part C: LLM stages

### A stage is a subgraph
`agent/agent/stages.py`: each LLM stage (triage, investigate, root_cause, confirm, plan, single)
is its own compiled StateGraph, run by the outer graph's node:
`START -> model -> tools -> model ... -> answer [-> answer] -> END`. The edges are code: a model
reply with tool calls goes to `tools`, one without goes to `answer`; a limit or a failed model
call ends the stage with `stage_error`, which the outer routing sends to escalate. The model
decides which tools to call and when it is ready to answer, never which node runs next.

- Limits (config.py, per stage): steps (model calls with tools: triage 5, investigate 15,
  root_cause 6, confirm 6, plan 5, single 25), seconds and tokens, plus tokens per incident.
  On its last step the model is told not to call tools; if it still does, the step limit is
  reached. Any limit -> `stage_error` -> escalate.
- Structured answers: `with_structured_output(schema, method="json_schema", include_raw=True)`
  (Gemini's response JSON schema), then checks in code (`schemas.problems`): every cited
  evidence id exists, every hypothesis cites support, planned actions convert to executor
  parameters (`to_params`, typed by policy.yaml). One repair round with the problems listed;
  a second failure fails the stage. Planned actions use flat optional fields (not a free-form
  object) because Gemini schemas want declared properties.
- Model calls (`llm.py`): the library's retries are off; we retry transient errors (429, 5xx,
  timeouts, connection) 4 times with exponential backoff and never retry refusals (auth, bad
  request, unknown model, context overflow). Each attempt is an `llm_call` event with model,
  prompt name and version, attempt, latency, tokens and the tool calls asked for. Gemini answered
  503 "high demand" during development and took 20-80 s per call; the retries and the stage
  time limits are sized for that.
- The case file (`case_file`): alerts, earlier stage outputs, the history of the current
  incident (guard refusal, human decision, execution, verification) and the evidence so far as
  full summaries, newest first, within 40k characters (older ones as one-line index entries).
  Each stage starts a fresh conversation from it, so a resumed stage is the same as a first run.
- Prompts: `agent/agent/prompts/*.md` with `version:` front matter, recorded per llm_call. They
  hold general responder guidance only; check-no-leaks scans them.
- Models: `AGENT_MODEL` (default gemini-3.6-flash) or `MODEL_TRIAGE`, `MODEL_INVESTIGATE`
  (also single), `MODEL_ROOT_CAUSE` (also confirm), `MODEL_PLAN`, `MODEL_POSTMORTEM`.

### Trade-offs (Part C)
- A crash inside a stage re-runs the stage from its start on resume (reads only; ids continue).
- The structured answer is a separate model call from the reasoning steps: one more call per
  stage, but the tool loop stays a normal tool-calling conversation and the answer is checked
  against a schema.

## Part D: guard, approval, execution, verification

- guard (`guard.py`, code only): 1-4 actions, none twice; the hypothesis' confidence at least
  POLICY_MIN_CONFIDENCE (0.7); each action allowed by catalog/policy.yaml read from disk
  (never_touch, actions per service, config keys with type and range, replicas, known feature
  flags); then the executor's dry run for this incident (policy, rate limits, locks, live
  preconditions). All problems go back to the planner in one `guard_reason`; after 2 returns
  the third refusal escalates. The guard duplicates the executor's policy on purpose: it
  catches a bad plan before a human sees it, and the executor stays the final word.
- await_approval: `interrupt()`; the proposal API on 127.0.0.1:8095 resumes it. On the host,
  `make pending`, `make review id=` (shows the root cause, the plan, the cited evidence with
  their queries, dry-runs every action, asks once on the terminal, signs one token per action
  with the approver key exactly like `make approve`, posts the decision) and
  `make reject id= reason=`. "n" asks for a reason (empty leaves it pending). Nothing is signed
  if any dry run refuses. APPROVAL_TIMEOUT_MIN (15) resumes as timeout -> escalate.
- execute (`execute.py`): each action with its own token, X-Responder-Id agent-<mode>, in
  order, stop at the first failure; tokens leave the state afterwards. A crash between the call
  and its event re-runs into 409 (token used) and escalates: never twice.
- verify (`verify.py`): every 15 s, the SLOs (slos.yaml) of every affected service (error
  ratio, p95; notifier queue depth and time since the last job; no traffic meets the SLO) and
  no firing non-info alert on an affected component. Recovered after VERIFY_HOLD_MIN (3) of
  passing checks in a row; not recovered at VERIFY_TIMEOUT_MIN (10). resolved_at = start of the
  passing stretch. Not recovered: back to root cause (with the failed fix in the case file) if
  fewer than 2 fixes were tried, else escalate. The model is not asked whether it worked.

### Trade-offs (Part D)
- One approval covers all actions of a proposal (one question, one token each): simpler for
  the human, and each token still binds one action's exact parameters.
- Verification blocks the single worker for up to 10 minutes; other incidents wait queued.
- Verification uses the same SLO queries for every incident; a scenario-specific resolution
  check (e.g. DB sessions back under half of max_connections) shows only through its alerts.

## Part E: escalation, postmortem, metrics

- escalate (code): the team comes from catalog/escalation.yaml for the service of the top
  hypothesis, else the first affected service, else the alerting service (teams by service,
  then on-call-db / platform `covers`, then vendors); `platform` when nothing matches. The
  escalated event carries the team, why that team, its `escalate_when` lines, the summary, the
  hypotheses, the actions tried and the verification: the handover a human needs. A fix that
  verified but whose plan said mitigate_and_escalate ends `mitigated_and_escalated`.
- postmortem (`postmortem.py`), for every incident: code builds the facts table (start, SLOs met
  again, time to recover, time to first proposal, approval wait, fix attempts, escalation), the
  timeline from the events (each row with its event number), the actions with their audit ids,
  the final hypotheses, the cited evidence (tool and exact query) and the agent's own usage
  (models, prompt versions, tokens and latency per stage, tool calls). The model writes only the
  narrative (title, summary, impact, root cause, went well/wrong, action items); every
  `[E#]`/`[#seq]` is checked to exist and summary, impact and root cause must cite something.
  One repair; then the report is written without a narrative. It never blocks closing.
  Markdown in the postmortem_written event; `make postmortem id=` -> reports/<incident>.md.
- Metrics (docs/metrics.md): agent_incidents_total, agent_stage_duration_seconds,
  agent_tool_calls_total, agent_llm_tokens_total, agent_llm_errors_total, agent_open_incidents
  on responder:9000. The responder is on none of Prometheus' networks, so Prometheus (job
  `agent`) scrapes read-gateway `/agent-metrics`, allowed from OBS_SUBNET only (403 from the
  responder network, checked by `make check-read-gateway`): no new network, no new path for the
  responder.
- `make incidents`, `make incident id=` (events, one line each) and `make postmortem id=` read
  the approval gateway (GET only). `make graph` writes docs/agent-graph.md (Mermaid, both modes)
  from the same build_graph/routing code.

### Trade-offs (Part E)
- The narrative is the one place the model writes prose a human may trust; citations are
  checked for existence, not for whether they support the sentence. The timeline and numbers
  next to it are code, so a reader can check the prose against them.
- The postmortem is written before the `closed` event and does not include it.
