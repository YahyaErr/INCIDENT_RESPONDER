# Security model

The responder (a person now, the agent in Phase 5) must be able to read everything it needs and
change things only through the action executor, with a human-approved token for that exact
action. Two layers enforce it and neither is trusted alone:

1. **Gate code**: the executor's checks (token, params hash, one-time jti, policy, rate limits,
   locks, live preconditions), the deployer's write token, the read gateway's allowlist.
2. **Networks and narrow permissions**: internal Docker networks, per-path socket proxies,
   Postgres roles tied to one network each by pg_hba, one secrets file per container.

Status: Phase 4 complete (networks, roles, deployer write token, secrets, read gateway,
inspector, executor and its socket proxy, approver keys and `make approve`, responder container).

## Networks

Every network is `internal: true` (no internet, no host) except the five `edge-*` networks, which
exist only so Docker can publish a port on 127.0.0.1 (it cannot publish from an internal network),
and `egress-out`, the egress proxy's way out (Phase 5).

| Network | Members | Purpose |
|---|---|---|
| backend | gateway, orders, inventory, payments, notifier, mock-provider, postgres, redis, migrate, k6, postgres-exporter, redis-exporter, cadvisor, node-exporter, prometheus, chaos | the application; Prometheus scrapes here |
| obs | prometheus, loki, alertmanager, grafana, alloy, read-gateway, inspector | observability stack; fixed subnet (`OBS_SUBNET`) for the webhook rule |
| responder | read-gateway, executor, responder | reads, executor calls, the alert webhook in; no host address (`inhibit_ipv4`) |
| ops | responder, ops-db | incident store + checkpoints (later: UI backend, eval runner); fixed subnet (`OPS_SUBNET`), no host address |
| egress | responder, egress-proxy | the responder's only way out; fixed subnet (`EGRESS_SUBNET`), no host address |
| egress-out | egress-proxy | the proxy's route to the internet (not internal) |
| approval | approval-gateway, responder | the proposal API, in; no host address |
| control | deployer, chaos, read-gateway, executor | clients of the deployer API |
| deploy-db | deployer, postgres | release migrations, flag history |
| deploy-docker | deployer, socket-proxy-deploy | the deployer's Docker API |
| inspect-db | postgres, inspector | role responder_read only (pg_hba) |
| executor-db | postgres, executor | roles responder_signal, flag_writer only (pg_hba) |
| exec-docker | executor, socket-proxy-exec | the executor's Docker API |
| exec-metrics | executor, prometheus | metrics scrape (keeps the executor off obs) |
| chaos-docker (chaos project) | chaos, chaos-docker-proxy | the injector's Docker API |
| edge-gateway | gateway | 127.0.0.1:8080 |
| edge-obs | grafana, prometheus, alertmanager | 127.0.0.1:3000, 9090, 9093 |
| edge-deployer | deployer | 127.0.0.1:8091 |
| edge-executor | executor | 127.0.0.1:8092 (debugging, `make approve`'s dry run) |
| edge-approval | approval-gateway | 127.0.0.1:8095 (proposals, incidents: `make pending/review/reject`) |
| chaos default (chaos project) | chaos | 127.0.0.1:8090 |

Subnets of the networks Postgres joins are fixed in `.env` (`BACKEND_SUBNET`, `DEPLOY_DB_SUBNET`,
`INSPECT_DB_SUBNET`, `EXECUTOR_DB_SUBNET`, 10.213.x, outside Docker's default pools) because
pg_hba.conf can only match addresses. `infra/postgres/hba/start.sh` renders pg_hba.conf from them
at every Postgres start.

## Who can reach what

Checked by probing from inside the containers (TCP connect; "-" = no route, the name does not
even resolve).

| From \ To | app services (:8000, :9001) | postgres | redis | prometheus | loki / grafana / alertmanager | deployer | executor | Docker API | internet |
|---|---|---|---|---|---|---|---|---|---|
| app services | yes (backend) | yes, as app_rw | yes | yes (no admin API) | - | - | - | - | - |
| prometheus | yes (scrape) | yes (port only) | yes | self | yes | - | yes (exec-metrics) | - | yes (edge-obs) |
| alertmanager, grafana | - | - | - | yes | yes | - | - | - | yes (edge-obs) |
| loki, alloy | - | - | - | yes | yes | - | - | alloy: read-only socket | - |
| deployer | - | yes, as admin (deploy-db) | - | - | - | self | - | socket-proxy-deploy | yes (edge-deployer) |
| chaos | yes | yes, as admin / app_rw | yes | yes | - | yes (control, token) | yes (control; token-gated) | chaos-docker-proxy | yes (default) |
| host (127.0.0.1) | gateway only | - | - | :9090 | grafana :3000, alertmanager :9093 | :8091 | :8092 | (docker CLI) | |

Inbound to the responder (Phase 5): read-gateway (`POST /hooks/alerts` from Alertmanager) and
approval-gateway (proposal and incident routes from the host) reach the orchestrator on
`responder:8000`; the executor shares the `responder` network and could too (it never does).
ops-db accepts only role `agent` from `OPS_SUBNET` (pg_hba).
| read-gateway | - | - | - | allowlisted reads | Loki reads | GET /deploys only | (no route configured) | - | - |
| inspector | - | yes, as responder_read (inspect-db) | - | yes (obs) | yes (obs) | - | - | - | - |
| executor | - | yes, as responder_signal / flag_writer (executor-db) | - | - | - | yes (control, write token) | self | socket-proxy-exec | yes (edge-executor) |
| responder (container) | - | - | - | via read-gateway (allowlisted reads) | Loki via read-gateway | changes via read-gateway | :8092 (and :9000 metrics) | - | Gemini API only, via egress-proxy (HTTPS) |
| ops-db | - | - | - | - | - | - | - | - | - |
| egress-proxy | - | - | - | - | - | - | - | - | CONNECT generativelanguage.googleapis.com:443 only |
| approval-gateway | - | - | - | - | - | - | - | - | - (forwards proposal routes to the responder) |

Published ports have outbound internet through their edge network; this was already true in
Phase 3 and is accepted for a local sandbox.

Last row: `make check-responder-isolation`, from inside the responder: only `read-gateway` and
`executor` resolve; 31 other service:port pairs (every app on 8000 and 9001, Postgres, Redis,
Prometheus, Loki, Alertmanager, Grafana, the deployer, chaos, every socket proxy), the internet,
and the host (every host address x every port the host listens on) are unreachable. Everything the responder reads goes through the read gateway; everything it
changes goes through the executor's gate. The executor's metrics port (9000) is reachable there
too: it exposes only `executor_actions_total` and the common process metrics, less than
`GET /audit`, which the responder may read anyway.

The executor sits on `control` (the spec's network list) to reach the deployer; chaos is on
`control` too, so the two can reach each other's port. Each side's API needs a token the other
does not hold (CHAOS_TOKEN; approval tokens).

## Read gateway

nginx allowlist (`infra/read-gateway/nginx.conf`); `make check-read-gateway` runs 43 cases from the
responder network.

| Path (GET only) | Upstream |
|---|---|
| `/prom/api/v1/query`, `/query_range`, `/series`, `/labels`, `/label/<name>/values` | Prometheus `/api/v1/...` |
| `/loki/loki/api/v1/query`, `/query_range`, `/labels`, `/label/<name>/values` | Loki `/loki/api/v1/...` |
| `/changes` | deployer `GET /deploys` |
| `/db/sessions`, `/db/sessions/detail`, `/db/locks`, `/db/long-transactions` | inspector |
| `POST /hooks/alerts`, source `OBS_SUBNET` only | the orchestrator `responder:8000/alerts` |
| `GET /agent-metrics`, source `OBS_SUBNET` only | the agent's metrics `responder:9000/metrics` (Prometheus job `agent`) |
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
| executor | DEPLOYER_WRITE_TOKEN, SIGNAL_DATABASE_URL (responder_signal), FLAG_DATABASE_URL (flag_writer); approver **public** key (mounted file) |
| ops-db | POSTGRES_PASSWORD (ops_admin), AGENT_DB_PASSWORD (initdb creates role agent) |
| responder | OPS_DATABASE_URL (role agent on ops-db), GOOGLE_API_KEY |
| read-gateway, socket-proxy-exec, egress-proxy, approval-gateway | none |

`GOOGLE_API_KEY` is the one value you provide: put it in `secrets/host.env` (the generator adds an
empty line for it), then `make secrets`; it is never generated or overwritten.

The approver's private key never enters a container. `secrets/approver/public/` (mode 755, the
public key only) is the one approver path mounted, into the executor.

## Deployer

`POST /deploy`, `/config`, `/scale` require `X-Deployer-Token` (constant-time compare; refused
when the deployer has no token configured). Holders: chaos, the executor, the host's
`make deploy`. `GET /deploys`, `/images`, `/migrations` are open to whoever can reach the deployer:
the control network and 127.0.0.1.

## Executor

`executor/README.md` has the API and the gate. Layers, from the outside in:

| Layer | What it stops |
|---|---|
| Networks | Only the responder network, `control` and 127.0.0.1 reach port 8092. The executor reaches only the deployer, its socket proxy and Postgres (as two narrow roles). |
| Gate step 1-3 | Anything not signed by the approver's Ed25519 key, expired (5 min), for other params/action/incident, or replayed. The private key stays on the host. |
| Gate step 4 | Anything `catalog/policy.yaml` does not allow: unknown services, never-touched services (postgres, mock-provider), unknown config keys or values (URL host allowlist, integer ranges), replica limits, protected Postgres sessions. |
| Gate step 5-6 | Repeating actions (sliding-window rate limits from the audit log), overlapping actions on one service (lock), rollbacks across a release migration, scale/pool changes over the connection budget, terminating a different session than the one approved. |
| socket-proxy-exec | Any Docker call except list, inspect, restart and start; inspect/restart/start only for containers named `<project>-(gateway|orders|inventory|payments|notifier|redis)-<n>`. Create, delete, exec, kill, stop, images, networks, volumes, logs: 403/405 (checked from inside the executor). |
| Postgres roles | responder_signal can only signal non-superuser backends; flag_writer can only update `feature_flags` (and its trigger writes the change row). |
| Audit log | Every attempt, allowed or refused, as a hash-chained, append-only SQLite row and a JSON line in Loki. |

Container hardening: uid 10001, read-only root filesystem, all capabilities dropped,
no-new-privileges; writable only `/data` (audit volume).

## Approver keys and tokens

| File | Mode | Who reads it |
|---|---|---|
| `secrets/approver/approver.key` (Ed25519, PKCS#8 PEM) | 600, folder 700 | `scripts/approve.py` on the host only; never mounted |
| `secrets/approver/public/approver.pub` | 644, folder 755 | the executor (folder mounted read-only at `/run/approver`) |
| `secrets/approver/issued.jsonl` | 600 | the host; one line per issued token (jti, action, params_hash, incident, approver, times; never the token) |

- `make keys` creates the pair once; `make keys force=1` rotates it, and every token signed with
  the old key is refused (401) from then on (the executor re-reads the public key on change).
- `make approve` shows the executor's dry run first and signs nothing when it is refused; it
  checks the executor's params_hash against its own; then asks `Approve? [y/N]` on `/dev/tty`
  (no terminal, no token). The token is valid 5 minutes from the approval, for one call.
- The private key is unencrypted and protected by file permissions (host account = approver). A
  passphrase would add a prompt per approval; anyone with the host account can approve anyway.
- The approval prompt is the human control: no script, agent or pipe may answer it.

## Responder container

| Property | Value |
|---|---|
| Image | `incident-lab/responder:1.1.0` (python 3.12 alpine: the agent's orchestrator + the stdlib tools, ~266 MB) |
| User | 10002, not root; `read_only` (no tmpfs), `cap_drop: ALL`, `no-new-privileges`, `init` |
| Networks | `responder`, `ops`, `egress`, `approval`; no ports, no Docker socket |
| Mounts | `catalog/` read-only (policy, SLOs, escalation, runbooks) |
| Environment | `READ_GATEWAY_URL`, `EXECUTOR_URL`, `RESPONDER_ID`, `AGENT_MODE`, `CATALOG_DIR`, `HTTPS_PROXY`, `NO_PROXY`, `LANGCHAIN_TRACING_V2=false`, and from `secrets/responder.env` its only two secrets: `OPS_DATABASE_URL` (role agent on ops-db) and `GOOGLE_API_KEY` |
| Can | read through read-gateway; call the executor (dry runs; real calls with a human's token); use ops-db; call the Gemini API through the egress proxy |

`make check-responder-isolation` runs a script inside it (reads and dry runs work; socket absent;
services, internet and host unreachable; ops-db and the proxy reachable; through the proxy only
`CONNECT generativelanguage.googleapis.com:443` succeeds, other hosts, ports and plain HTTP get
403, and the Gemini host is unreachable without the proxy; writes/admin through the gateway 403;
act without or with a bad token 401; secrets only `OPS_DATABASE_URL` and `GOOGLE_API_KEY`, the
only DB URL is the agent's on ops-db; uid, read-only filesystem, no capabilities,
no-new-privileges) and checks from the host its Docker config (exactly the four networks, only
the catalog mount, read-only) and that no other secret value from `secrets/host.env` or the
private key appears in its environment (values never enter the container).

## Egress proxy

tinyproxy 1.11.3 (Alpine package, our own image `infra/egress-proxy/`), on `egress` and
`egress-out`. `FilterDefaultDeny` with `FilterURLs`: the filter sees `host:port` for CONNECT and
the full URL for plain HTTP, so the single rule `^generativelanguage\.googleapis\.com:443$`
admits HTTPS tunnels to the Gemini API and nothing else (no plain HTTP, no other port, no
look-alike suffix). `Allow EGRESS_SUBNET`, `ConnectPort 443`, read-only, no capabilities. It
logs every CONNECT. The google-genai SDK uses `HTTPS_PROXY` (httpx `trust_env`); internal
calls are plain HTTP and listed in `NO_PROXY`. LangSmith tracing is off
(`LANGCHAIN_TRACING_V2=false`) and its host is not allowed anyway.

## ops-db

`postgres:18.7-alpine3.23` (the app database's image), its own volume `ops_data`, only on `ops`.
Superuser `ops_admin` (initdb only, `OPS_DB_ADMIN_PASSWORD`); role `agent` owns database `ops`
(`AGENT_DB_PASSWORD`, not a superuser, connection limit 20). pg_hba: `agent` from `OPS_SUBNET`,
everything else rejected. Holds the incident store (incidents, append-only events, proposals) and
LangGraph's checkpoint tables. Approval tokens pass through the graph state (and so a
checkpoint) between the decision and execute; they are single use and expire after 5 minutes,
and execute clears them. Events record only how many tokens were given.

### Internal networks and the host
An `internal: true` network has no route out, but Docker still gives the host an address on the
bridge, so a container can reach host services listening on `0.0.0.0` through it (found during
Part E: a host process on 0.0.0.0:11200 answered from the responder). The `responder` network
therefore sets `com.docker.network.bridge.inhibit_ipv4: "true"`, and so does every network the
responder joins in Phase 5 (`ops`, `egress`, `approval`): the host has no address on them
and every host address and listening port is unreachable (checked). The other internal networks
(backend, obs, control, ...) still have a host address; their members are trusted components, but
any host service bound to 0.0.0.0 is reachable from them. Changing a network's options needs the
network recreated (`make down && make up`).
