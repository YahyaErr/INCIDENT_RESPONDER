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

Status: Part A (infrastructure, incident store, graph skeleton). The LLM stages, tools, guard,
execution, verification and postmortem are placeholders until Parts B-E: a real alert opens an
incident and escalates with "triage: not implemented yet".

Tests: `make test` (or `uv run --package agent pytest -q agent/tests`) starts a throwaway
`postgres:18.7-alpine3.23` container; set `AGENT_TEST_DATABASE_URL` to use an existing server.

Host API (approval-gateway, 127.0.0.1:8095): `curl 127.0.0.1:8095/proposals?status=pending`,
`curl 127.0.0.1:8095/incidents`, `curl 127.0.0.1:8095/incidents/<id>`.
