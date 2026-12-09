# Autonomous Incident Responder

A local docker-compose sandbox of small microservices with full observability, where a chaos
injector breaks things (memory leaks, bad deploys, DB connection exhaustion) and an LLM agent
diagnoses the incident, proposes a fix through an allowlisted executor after human approval,
verifies recovery and writes a postmortem. An eval harness measures MTTR and root-cause accuracy
across ~40 scenarios, and a Next.js UI shows a live timeline.

## Prerequisites
- Docker with Compose v2
- make
- [uv](https://docs.astral.sh/uv/)
- Windows users: use WSL

## Observability
Grafana http://localhost:3000 (admin / `GRAFANA_ADMIN_PASSWORD` from `secrets/host.env`), Prometheus
http://localhost:9090, Alertmanager http://localhost:9093. Ports are configurable in `.env`.

## Deploys
Deployer API http://localhost:8091: `make images` builds every release, `make deploy s=payments
tag=1.0.1` rolls one out, `make deploys` shows what changed (deploys, config, scaling, feature
flags). `make up` restores the baseline tags from `.env`.

## Chaos and drills
The chaos injector (127.0.0.1:8090, separate compose project) breaks things on demand:
`make scenarios`, `make verify-scenario id=S03`, `make verify-all`, `make soft-reset`.
Practice incidents: `make drill`, then `make drill-done` (docs/drills.md). `make check-no-leaks`
checks that nothing the responder sees gives the answer away.

## Responder and executor (Phase 4)
The responder works in a locked-down container (`make responder-shell`) that reaches only the read
gateway (Prometheus, Loki, change history, database sessions: `q`, `logs`, `changes`, `alerts`,
`db`) and the action executor (`act`). Every change needs a human approval:

```
make keys                          # once: approver key pair (private key stays on the host)
act rollback '{"service":"payments","tag":"1.0.0"}' --incident inc-0001 --dry-run   # in the responder
make approve action=rollback incident=inc-0001 params='{"service":"payments","tag":"1.0.0"}'
act rollback '{"service":"payments","tag":"1.0.0"}' --incident inc-0001 --token <token>
```

The executor (127.0.0.1:8092 for debugging and `make approve` only) checks the token, the exact
params, single use, `catalog/policy.yaml`, rate limits, a per-service lock and live preconditions,
and audits every attempt. `make check-responder-isolation` and `make test-executor` prove it;
docs/security.md has who can reach what.

## Quick start
```
cp .env.example .env
make up      # creates secrets/ (make secrets), builds + starts everything, waits healthy, seeds
make smoke   # end-to-end check (needs curl + python3)
make load RATE=20 DURATION=3m
make check-obs  # metrics, logs and tracing end to end
make keys    # approver key pair for executor tokens
make test    # unit tests
make help    # all commands
```

Status: Phase 4
