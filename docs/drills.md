# Drills

A drill is a practice incident: the chaos injector breaks something at random under load, you
respond as the on-call engineer, and the result becomes part of the human baseline
(eval/human_baseline.csv) that the agent is later compared against (Phase 6).

## Run one
```
make drill            # soft reset, start load, inject a random scenario (not shown), record the start
# ... investigate and fix ...
make drill-done       # asks your outcome + diagnosis, checks recovery, records, then reveals the answer
```
- `make drill id=S06` picks a specific scenario (for testing; it spoils the drill).
- Load runs for `DRILL_DURATION` (default 60m) at `RATE` (default 20 rps).
- Symptoms can take a few minutes to show (a leak needs time to grow). Do not look at the
  chaos injector, `chaos/scenarios/` or the scenario ids while a drill is running.
- `make drill-done` asks two questions before revealing anything: your outcome (`resolve`,
  `mitigate_and_escalate` or `escalate_only`) and a one-line diagnosis (service + cause). Pass
  them as `make drill-done outcome=resolve diagnosis="..."` to skip the prompts.
- `make drill-done record=0` checks and reveals without appending to eval/human_baseline.csv: use it
  when the responder is not a human working alone (for example the Phase 4 responder-container
  drills), so the human baseline stays human.
- It then checks the scenario's recovery condition (`resolved_when`: a PromQL condition that must
  hold for some minutes), computes the time to resolve from the first non-info alert, appends a
  row to eval/human_baseline.csv, stops the load and prints the ground truth, the expected
  outcome, the valid fixes and the traps.
- Run `make drill-done` once the system has been healthy for a few minutes (the condition needs
  its full window); for an escalation, run it when you would hand over.

## What you may use (the same view the agent will have, plus manual hands)
- Grafana http://localhost:3000: dashboards (overview, service, database, cache-queue), Explore
  for Prometheus and Loki.
- Alerts: Grafana alerting view, Alertmanager http://localhost:9093, `make alerts`.
- Prometheus http://localhost:9090.
- Change history: `make deploys [s=<service>] [since=2h]` or the deployer API
  http://localhost:8091/deploys.
- catalog/: services.yaml, slos.yaml, escalation.yaml, runbooks/.
- Fixes:
  - deployer API: `make deploy s=<service> tag=<x.y.z> actor=<you>`, `POST /config`, `POST /scale`
  - `docker compose ... start|restart <service>` (see `make ps`)
  - psql as admin: `docker compose exec postgres psql -U app shop` (pg_stat_activity,
    pg_terminate_backend, feature flags with `set local app.actor = '<you>'`)
  - redis-cli: `docker compose exec redis redis-cli`

## Not allowed
- The chaos injector API (port 8090), `chaos/`, `.drill.json`, the fault-flag control ports.
- `make reset` / `make soft-reset` / `make up` during a drill (they restore the baseline for you).
- Reading the source code to find the bug. Logs, metrics and the change history only, as the agent.

## Escalating
An escalation is a valid outcome: write down who you would page (catalog/escalation.yaml) and
with what evidence, then run `make drill-done` with `outcome=mitigate_and_escalate` or
`escalate_only`.
