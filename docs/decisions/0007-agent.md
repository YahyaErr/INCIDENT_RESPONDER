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
