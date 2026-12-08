# Security model

The responder (a person now, the agent in Phase 5) must be able to read everything it needs and
change things only through the action executor, with a human-approved token for that exact
action. Two layers enforce it and neither is trusted alone:

1. **Gate code**: the executor's checks (token, params hash, one-time jti, policy, rate limits,
   locks, live preconditions), the deployer's write token, the read gateway's allowlist.
2. **Networks and narrow permissions**: internal Docker networks, per-path socket proxies,
   Postgres roles tied to one network each by pg_hba, one secrets file per container.

Status: Phase 4 Part B (networks, roles, deployer write token, secrets, read gateway,
inspector). The executor and the responder are added in Parts C-E; their rows are marked (planned).

## Networks

Every network is `internal: true` (no internet, no host) except the three `edge-*` networks, which
exist only so Docker can publish a port on 127.0.0.1 (it cannot publish from an internal network).

| Network | Members | Purpose |
|---|---|---|
| backend | gateway, orders, inventory, payments, notifier, mock-provider, postgres, redis, migrate, k6, postgres-exporter, redis-exporter, cadvisor, node-exporter, prometheus, chaos | the application; Prometheus scrapes here |
| obs | prometheus, loki, alertmanager, grafana, alloy, alert-sink, read-gateway, inspector | observability stack; fixed subnet (`OBS_SUBNET`) for the webhook rule |
| responder | read-gateway (planned: responder, executor) | the responder's only network |
| control | deployer, chaos, read-gateway (planned: executor) | clients of the deployer API |
| deploy-db | deployer, postgres | release migrations, flag history |
| deploy-docker | deployer, socket-proxy-deploy | the deployer's Docker API |
| inspect-db | postgres, inspector | role responder_read only (pg_hba) |
| executor-db | postgres (planned: executor) | roles responder_signal, flag_writer only (pg_hba) |
| chaos-docker (chaos project) | chaos, chaos-docker-proxy | the injector's Docker API |
| edge-gateway | gateway | 127.0.0.1:8080 |
| edge-obs | grafana, prometheus, alertmanager | 127.0.0.1:3000, 9090, 9093 |
| edge-deployer | deployer | 127.0.0.1:8091 |
| chaos default (chaos project) | chaos | 127.0.0.1:8090 |

Subnets of the networks Postgres joins are fixed in `.env` (`BACKEND_SUBNET`, `DEPLOY_DB_SUBNET`,
`INSPECT_DB_SUBNET`, `EXECUTOR_DB_SUBNET`, 10.213.x, outside Docker's default pools) because
pg_hba.conf can only match addresses. `infra/postgres/hba/start.sh` renders pg_hba.conf from them
at every Postgres start.

## Who can reach what

Checked by probing from inside the containers (TCP connect; "-" = no route, the name does not
even resolve).

| From \ To | app services (:8000, :9001) | postgres | redis | prometheus | loki / grafana / alertmanager | deployer | Docker API | internet |
|---|---|---|---|---|---|---|---|---|
| app services | yes (backend) | yes, as app_rw | yes | yes (no admin API) | - | - | - | - |
| prometheus | yes (scrape) | yes (port only) | yes | self | yes | - | - | yes (edge-obs) |
| alertmanager, grafana | - | - | - | yes | yes | - | - | yes (edge-obs) |
| loki, alloy, alert-sink | - | - | - | yes | yes | - | alloy: read-only socket | - |
| deployer | - | yes, as admin (deploy-db) | - | - | - | self | socket-proxy-deploy | yes (edge-deployer) |
| chaos | yes | yes, as admin / app_rw | yes | yes | - | yes (control, token) | chaos-docker-proxy | yes (default) |
| host (127.0.0.1) | gateway only | - | - | :9090 | grafana :3000, alertmanager :9093 | :8091 | (docker CLI) | |
| read-gateway | - | - | - | allowlisted reads | Loki reads; alert-sink (webhook) | GET /deploys only | - | - |
| inspector | - | yes, as responder_read (inspect-db) | - | yes (obs) | yes (obs) | - | - | - |
| responder network | - | - | - | - | - | - | - | - |

Published ports have outbound internet through their edge network; this was already true in
Phase 3 and is accepted for a local sandbox.

Last row: probed from a throwaway container on the `responder` network: only `read-gateway:8080`
resolves. Everything the responder reads goes through it.

## Read gateway

nginx allowlist (`infra/read-gateway/nginx.conf`); `make check-read-gateway` runs 43 cases from the
responder network.

| Path (GET only) | Upstream |
|---|---|
| `/prom/api/v1/query`, `/query_range`, `/series`, `/labels`, `/label/<name>/values` | Prometheus `/api/v1/...` |
| `/loki/loki/api/v1/query`, `/query_range`, `/labels`, `/label/<name>/values` | Loki `/loki/api/v1/...` |
| `/changes` | deployer `GET /deploys` |
| `/db/sessions`, `/db/sessions/detail`, `/db/locks`, `/db/long-transactions` | inspector |
| `POST /hooks/alerts`, source `OBS_SUBNET` only | alert-sink `/alerts` (Phase 5: orchestrator) |
| anything else, any other method | 403 |

- Each route is an exact `location` (or an anchored regex for label names) with a fixed upstream
  URI. nginx decodes `%XX`, merges slashes and resolves `..` before matching, and the client's
  path is never forwarded, so path tricks cannot reach another upstream endpoint.
- Limits: body 1 KB (1 MB on the webhook), headers up to 16 KB, timeouts 3s connect / 30s read /
  10s client. Authorization, Cookie, X-Forwarded-For and X-Scope-OrgID are stripped.
- Access log: JSON to stdout (Loki, `service="read-gateway"`) with method, path, status and
  duration, without query strings. Refused requests also appear in nginx's error log with the
  full request line (kept: attempts at forbidden actions are worth seeing).
- Runs as uid 101 with a read-only filesystem, tmpfs /tmp, all capabilities dropped,
  no-new-privileges. Healthcheck on 127.0.0.1:8081 inside the container.

## Postgres roles and pg_hba

| Role | Privileges | May connect from | Limit |
|---|---|---|---|
| admin (`POSTGRES_USER`) | superuser | backend (migrate, chaos), deploy-db (deployer) | - |
| app_rw | DML on app tables | backend | - |
| monitoring | pg_monitor, reserved slots | backend | - |
| responder_read | pg_read_all_stats, reserved slots; no table access | inspect-db | 2 |
| responder_signal | pg_signal_backend, pg_read_all_stats, reserved slots | executor-db | 1 |
| flag_writer | feature_flags select/update, feature_flag_changes insert | executor-db | 2 |

Everything else is rejected by the last pg_hba line. `local` (inside the Postgres container) is
trusted for the healthcheck and `docker compose exec postgres psql`.

## Secrets

`make secrets` (`scripts/gen-secrets.py`) writes `secrets/` (mode 700, git-ignored):
`host.env` holds every secret and is read only by the Makefile and host scripts, never mounted;
`<container>.env` files hold only what each container needs:

| Container | Secrets |
|---|---|
| postgres | POSTGRES_PASSWORD |
| migrate | admin password, passwords of every role it creates |
| orders, inventory, payments, notifier | DATABASE_URL (app_rw), CONTROL_TOKEN |
| gateway, mock-provider | CONTROL_TOKEN |
| deployer | ADMIN_DATABASE_URL, DEPLOYER_WRITE_TOKEN |
| chaos | CHAOS_TOKEN, CONTROL_TOKEN, ADMIN_DATABASE_URL, APP_DATABASE_URL, DEPLOYER_WRITE_TOKEN |
| grafana | GF_SECURITY_ADMIN_PASSWORD |
| postgres-exporter | DATA_SOURCE_NAME (monitoring) |
| inspector | DATABASE_URL (responder_read) |
| read-gateway | none |

## Deployer

`POST /deploy`, `/config`, `/scale` require `X-Deployer-Token` (constant-time compare; refused
when the deployer has no token configured). Holders: chaos, the executor (planned), the host's
`make deploy`. `GET /deploys`, `/images`, `/migrations` are open to whoever can reach the deployer:
the control network and 127.0.0.1.
