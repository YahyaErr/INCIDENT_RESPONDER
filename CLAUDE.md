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
1. Services  <- done
2. Observability  <- done
3. Chaos + deployer
4. Executor + safety
5. Agent v1
6. Eval
7. Agent v2 + 40 scenarios
8. UI
9. Deploy

Only build the current phase. Don't pull later-phase work forward.

## Folder map
- services/{gateway,orders,inventory,payments,notifier,mock-provider}/  the microservices (uv workspace members)
- services/common/  shared package: config, db (single connection helper), http, logging, app factory
- infra/postgres/  migrations/*.sql, migrate.sh (one-off compose service), seed.sql
- infra/k6/  load.js
- infra/prometheus/  prometheus.yml, rules/{recording,alerts}.yml, tests/ (promtool rule tests)
- infra/alertmanager/  routing to alert-sink; infra/alert-sink/  temporary webhook receiver (uv workspace member)
- infra/loki/, infra/alloy/  log storage and shipping; infra/grafana/  provisioning + dashboards/*.json
- catalog/slos.yaml  SLOs; alert thresholds must match it
- docs/metrics.md  every metric name, type and label (the agent's tools rely on it)
- catalog/services.yaml  ports, dependencies, owners, DB pool budget (agent reads this)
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
- `make up`: build, start everything (app + observability), wait until healthy, seed (needs `.env`: `cp .env.example .env`)
- `make down`: stop (keeps volumes); `make reset`: down -v, then up
- `make build`, `make ps`, `make logs [s=<service>]`, `make seed`
- `make smoke`: end-to-end check through the gateway (needs curl and python3 on the host)
- `make load [RATE=20] [DURATION=10m]`: k6 load, thresholds http_req_failed<0.1%, p95<300ms
- `make lint`: ruff, hadolint, promtool (check config/rules, test rules), amtool
- `make targets`: Prometheus target health; `make alerts`: what alert-sink received
- `make check-obs`: targets up, build_info, Loki logs per service, one trace across 4 services
- `make inject id=<scenario>`, `make eval`: placeholders (Phases 3, 6)

## Architecture notes (Phase 1)
- Only the gateway is published (127.0.0.1:8080). Everything else is on the internal `backend`
  network; the gateway also joins `edge` to publish its port. Postgres/redis have no host ports.
- Gateway routes: /api/orders[/id] -> orders, /api/stock/* -> inventory,
  /api/payments/{id} -> payments, POST /api/payments/refund -> payments /refund.
- Order flow: reserve (inventory, returns unit_price) -> insert pending -> pay -> paid/payment_failed
  (release stock on failure) -> RPUSH "notifications". No DB connection is held across HTTP calls.
- Fault-flag hook points for Phase 3: `common/db.py` `connection()` (connection leak),
  `inventory/cache.py` (memory leak), `common/app.py` `_add_middleware` (metrics, Phase 2),
  `common/logging.py` (JSON logs, Phase 2).
- Image tags come from `.env` (`<SERVICE>_TAG`); images are `incident-lab/<service>:<tag>`.

## Observability (Phase 2)
- Host ports (127.0.0.1, configurable in .env): Grafana 3000 (admin / GRAFANA_ADMIN_PASSWORD),
  Prometheus 9090, Alertmanager 9093, gateway 8080. Everything else is internal.
- App metrics on internal port 9000. Instrumentation lives only in services/common:
  middleware.py (RED + access log + trace id), http.py (client metrics, X-Request-ID
  propagation), db.py (pool metrics, application_name), metrics.py, logging.py (JSON).
- Metric naming rules: snake_case; `_total` counters; `_seconds`/`_bytes` units; `service` on
  every app metric; `route` = template only; no ids/trace ids/raw paths in labels. Add new
  metrics to docs/metrics.md.
- Loki labels are only `service` and `level`. trace_id/route are structured metadata.
- Dashboards (uids): overview, service (?var-service=), database, cache-queue.
- Alerts -> Alertmanager -> alert-sink (Phase 5: the agent). Rule thresholds mirror
  catalog/slos.yaml via slo:* recording rules. Runbook links: catalog/runbooks/<category>.md
  with categories availability, restarts, errors, latency, memory, capacity, db-pool,
  db-connections, db-locks, cache, queue, dependency.

## DB pool budget (Postgres max_connections=100, 1 replica each)
orders 10 + inventory 10 + payments 10 + notifier 3 = 33 max. gateway and mock-provider have no
DB. The other 67 are headroom (migrate/seed, admin, Phase 2 exporters). Source of truth:
catalog/services.yaml and the DB_POOL_* values in docker-compose.yml; change all together.

## Rules
- The agent must never get shell access; all changes go through the executor allowlist.
- Ground truth for scenarios must never be readable by the agent.
- Every service must expose metrics, JSON logs and a build_info version label.
- Pin all image versions (never `latest`).
