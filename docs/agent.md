# The incident-response agent (Phase 5)

An LLM agent (Gemini via LangChain, orchestrated by LangGraph) that runs inside the responder
container. It receives alerts, investigates through the read gateway, finds a root cause,
proposes a fix, waits for a human, executes the approved fix through the executor, verifies it
against the SLOs and writes a postmortem. Every step is an event in ops-db. Design and
trade-offs: docs/decisions/0007-agent.md; the graph: docs/agent-graph.md (`make graph`).

## What decides what

| Decided by code | Decided by the model |
|---|---|
| which node runs next (every edge is a function of the state) | which read tools to call, with which arguments |
| step, time and token limits; retries; repairs | the triage summary, findings, hypotheses and confidence |
| which evidence ids exist; whether citations are real | the plan (actions from the allowlist, or escalate) |
| policy, confidence floor, action count, executor dry run (guard) | the postmortem narrative |
| whether the fix worked (SLO checks, 3 minutes held) | |
| who to escalate to (escalation.yaml) | |
| the timeline and every number in the postmortem | |

A human approves every action (`make review`), on the host, with a key the agent never sees.
The executor checks the signed token, policy, rate limits, locks and live state again.

## The flow

1. **Alert** (Alertmanager -> read-gateway `/hooks/alerts` -> orchestrator). An alert sharing a
   service with an incident created in the last 15 minutes is attached to it; info alerts never
   open one; one incident runs at a time, others are queued.
2. **triage** (5 steps): what is affected, how badly, first questions.
3. **investigate** (15 steps): findings with evidence, a timeline, what was ruled out.
4. **root_cause** (6 steps): 1-3 ranked hypotheses (service, category, mechanism, trigger,
   confidence, supporting evidence). If the top two are within 0.2, **confirm** runs a
   discriminating check (at most 2 rounds).
5. **plan** (5 steps): actions for the executor (restart, rollback, scale, set_config,
   toggle_flag, pg_terminate), or escalate only; it can dry-run actions with `check_action`.
6. **guard**: code checks; a refusal goes back to plan (2 times), then escalates.
7. **await_approval**: a proposal; `make pending`, `make review id=`, `make reject id= reason=`.
   15 minutes without a decision = timeout -> escalate.
8. **execute**: each action with its own token; the first failure stops.
9. **verify**: every 15 s; recovered after 3 minutes of met SLOs and no firing alerts on the
   affected services; 10 minutes without that = not recovered -> back to root_cause (2 fixes
   at most), then escalate.
10. **escalate** (when needed): team from catalog/escalation.yaml with a handover.
11. **postmortem**: always; `make postmortem id=` -> reports/<incident>.md.

`AGENT_MODE=single` replaces steps 2-5 with one stage (25 steps) that does all of it.

## Running it

- The agent runs whenever the stack is up (`make up`): the responder container's main process.
- It needs `GOOGLE_API_KEY` in secrets/host.env, then `make secrets` and a responder restart.
- Models: `AGENT_MODEL` in .env (default gemini-3.6-flash), or per stage `MODEL_TRIAGE`,
  `MODEL_INVESTIGATE`, `MODEL_ROOT_CAUSE`, `MODEL_PLAN`, `MODEL_POSTMORTEM`.
- Follow an incident: `make incidents`, `make incident id=<incident>`; Prometheus: `agent_*`.
- After a restart the orchestrator resumes open incidents from their LangGraph checkpoint
  (Postgres); a proposal still waits; a decision lost in the restart escalates (tokens are
  never stored).

## Limits and settings (responder env)

| Setting | Default | Meaning |
|---|---|---|
| AGENT_MODE | staged | staged or single |
| POLICY_MIN_CONFIDENCE | 0.7 | the guard's confidence floor |
| APPROVAL_TIMEOUT_MIN | 15 | pending proposal -> timeout -> escalate |
| VERIFY_HOLD_MIN / VERIFY_TIMEOUT_MIN | 3 / 10 | verification |
| steps / seconds / tokens per stage | config.py | any limit -> escalate |

## What the agent can reach

read-gateway (Prometheus, Loki, change history, DB session views; GET only), the executor
(dry runs; real actions only with a human's token), ops-db (its own store) and the Gemini API
through the egress proxy. No shell, no Docker, no other secrets. See docs/security.md.

## Tests

`make test` runs agent/tests against a throwaway Postgres: a scripted fake chat model (tool calls
and answers), a fake read gateway and executor, a fake clock. One test per path: happy path,
confirm round, guard refusal then success, human rejection, approval timeout, verification
fails then a second fix, verification fails twice, step limit, invented evidence id, invalid
output repaired, crash and resume, alert correlation, postmortem citations, escalation team,
metrics; plus the read tools against recorded fixtures.
