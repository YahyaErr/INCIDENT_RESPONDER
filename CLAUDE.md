# CLAUDE.md

## Project
An "autonomous incident responder": a docker-compose sandbox of 5 small microservices
(gateway, orders, inventory, payments, notifier) plus Postgres, Redis, a mock payment provider,
Prometheus, Loki (with Grafana Alloy), Grafana and Alertmanager. A chaos injector causes failures
(memory leaks, bad deploys, DB connection exhaustion). An LLM agent diagnoses them, proposes fixes
through an allowlisted action executor (after human approval), verifies recovery and writes
postmortems. An eval harness measures MTTR and root-cause accuracy across ~40 scenarios. A Next.js
UI shows a live timeline.

Stack: Python 3.12, FastAPI, uv; Next.js + TypeScript (UI); Docker Compose v2; ruff, hadolint,
prettier (UI); GitHub Actions. See docs/decisions/0001-tech-stack.md.

## Phase plan
0. Foundation (repo layout, compose with postgres/redis, Makefile, CI)  <- done
1. Services
2. Observability
3. Chaos + deployer
4. Executor + safety
5. Agent v1
6. Eval
7. Agent v2 + 40 scenarios
8. UI
9. Deploy

Only build the current phase. Don't pull later-phase work forward.

## Folder map
- services/{gateway,orders,inventory,payments,notifier,mock-provider}/  the microservices
- infra/{prometheus,alertmanager,loki,alloy,grafana}/  observability config
- chaos/  chaos injector and scenario ground truth
- executor/  allowlisted action executor
- deployer/  deploys good/bad service versions
- agent/  LLM incident responder
- eval/  eval harness
- ui/  Next.js UI
- catalog/runbooks/  runbooks for the agent
- scripts/  helper scripts (wait-healthy.sh)
- docs/decisions/  decision records

## Make commands
- `make help`: list targets
- `make up` / `make down`: start / stop the stack (needs `.env`: `cp .env.example .env`)
- `make reset`: down -v, up, wait until healthy
- `make ps`, `make logs [s=<service>]`
- `make lint`: ruff + hadolint
- `make load`, `make inject id=<scenario>`, `make eval`: placeholders (Phases 1, 3, 6)

## Rules
- The agent must never get shell access; all changes go through the executor allowlist.
- Ground truth for scenarios must never be readable by the agent.
- Every service must expose metrics, JSON logs and a build_info version label.
- Pin all image versions (never `latest`).
