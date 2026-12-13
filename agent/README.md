# agent

LLM incident-response agent (Phase 5): receives alerts, investigates through the read gateway,
proposes fixes, waits for a human's approval, executes through the action executor, verifies
recovery and writes a postmortem. No shell access, ever. Runs in the responder container.
Decisions: ../docs/decisions/0007-agent.md.

| File | What |
|---|---|
| `agent/main.py` | FastAPI app (port 8000): `POST /alerts`, `GET /alerts`, `/incidents`, `/proposals`, `POST /proposals/{id}/decision` |
| `agent/orchestrator.py` | correlation, one incident at a time (queue), the single worker, approval timeouts, resume after restart |
| `agent/graph.py`, `agent/routing.py` | the LangGraph StateGraph; every edge is a conditional edge on plain routing functions |
| `agent/nodes.py` | code nodes (await_approval with `interrupt()`, escalate, postmortem), node event recording |
| `agent/state.py` | the typed graph state |
| `agent/store.py`, `agent/migrations/` | incident store on ops-db: incidents, append-only events, proposals |
| `agent/alerts.py` | Alertmanager webhook parsing |
| `agent/tools/` | the 18 read tools (`registry.py`: which stage gets which), `base.py` (results, evidence ids, redaction), `summarize.py` (series stats, change points, error signatures) |
| `agent/stages.py` | LLM stages as subgraphs (model -> tools -> answer), limits, the case file |
| `agent/llm.py`, `agent/schemas.py`, `agent/prompts/` | model calls (retries, llm_call events), answer schemas and checks, versioned prompts |
| `agent/config.py`, `agent/metrics.py` | limits and models; agent_* metrics |
| `agent/guard.py`, `agent/execute.py`, `agent/verify.py` | code nodes: plan checks and dry runs, approved actions with their tokens, SLO verification |
| `agent/postmortem.py`, `agent/graph_doc.py` | postmortem (timeline in code, cited narrative); `make graph` |

Status: Parts A-E (infrastructure, read tools, LLM stages, guard/approval/execution/verification,
escalation/postmortem/metrics). How it works and how to run it: docs/agent.md.

Approving on the host: `make pending`, then `make review id=<proposal>` (dry runs, one y/N
question answered by a person, one signed token per action) or `make reject id=<proposal>
reason='...'`.

## Tools
Each is a LangChain `@tool` with a pydantic argument schema (enums for services, runbooks and
actions; bounded windows), returning `(content, artifact)`. The model reads `content`:

    <tool_output tool="what_changed" evidence="E4">
    evidence: E4
    query: GET /changes?since=60m
    2 changes in the last 60m, newest first
    ...
    </tool_output>

The summary is computed in code (at most 1500 characters), redacted (tokens, keys, passwords,
credentials in URLs, emails, private keys, long hashes) and wrapped so the data cannot close the
block. `query` is exact (PromQL with its time range, LogQL, the gateway path) so a person can run
it again. Evidence ids (E1, E2, ...) are assigned in code on success only, continue across stages,
and go in the artifact for the event store. Failures (bad query, 4xx/5xx, timeouts, invalid
arguments) come back as `error: ...` results with no evidence id; a tool never raises.

| Tool | Source |
|---|---|
| `get_active_alerts` | Prometheus `ALERTS`, `ALERTS_FOR_STATE` |
| `service_catalog`, `read_runbook` | catalog/ (read-only mount) |
| `query_metrics`, `compare_windows`, `resource_usage`, `container_status`, `queue_status`, `cache_status` | `/prom/api/v1/query[_range]` |
| `search_logs`, `top_error_signatures`, `get_trace` | `/loki/loki/api/v1/query_range` |
| `what_changed` | `/changes` (deployer history) |
| `db_sessions`, `db_session_detail`, `db_locks`, `db_long_transactions` | `/db/...` (inspector views) |
| `check_action` | executor `POST /actions/<a>?dry_run=true` with the incident's id (changes nothing) |

Fixtures: `make record-tool-fixtures name=<name>` calls every tool against the live stack (a
one-off container from the responder image on the responder network, this checkout mounted
read-only) and saves the HTTP exchanges and outputs to `tests/fixtures/<name>.json`; the tests
replay them and expect the same output. After an intentional format change:
`uv run --package agent python agent/tests/record_fixtures.py rerender agent/tests/fixtures/<name>.json`.

Tests: `make test` (or `uv run --package agent pytest -q agent/tests`) starts a throwaway
`postgres:18.7-alpine3.23` container; set `AGENT_TEST_DATABASE_URL` to use an existing server.

Host API (approval-gateway, 127.0.0.1:8095): `curl 127.0.0.1:8095/proposals?status=pending`,
`curl 127.0.0.1:8095/incidents`, `curl 127.0.0.1:8095/incidents/<id>`.
