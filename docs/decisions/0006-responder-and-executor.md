# 0006: Responder, read gateway and action executor (Phase 4)

Numbered 0006 because 0004 is the fault-flags record.

## Context
Phase 5's agent (and a person until then) handles incidents. It must read Prometheus, Loki, the
change history and database sessions, and change the system only through an allowlisted
executor, with a human-signed one-time token per action. Everything else must be unreachable.
The model of safety: the gate code is the first defense, networks and narrow permissions the
second; never rely on only one. Who can reach what: docs/security.md.

## Part A: networks, Postgres roles, deployer write protection, secrets

### Networks
- Every network is internal except `edge-gateway`, `edge-obs` and `edge-deployer`. Docker cannot
  publish a port from an internal-only network, so each published service needs one non-internal
  network. Phase 3 had a single `edge` network shared by the gateway, Grafana, Prometheus,
  Alertmanager and the deployer, which connected the app's entry point to the tooling; now each
  edge network holds only what it publishes.
- The deployer left `backend`: it needs only Postgres (new `deploy-db` network), its Docker proxy
  and its clients (`control`). App services can no longer reach it at all; the write token is a
  second layer, not the only one.
- The chaos injector keeps its own socket proxy (start/stop/restart/kill/pause only) and reaches
  the deployer API over `control`, like the executor will. Sharing the deployer's proxy would have
  given it create/delete, or needed per-client label allowlists in one proxy.
- Alloy keeps its read-only socket mount (unchanged; see 0002) and is only on `obs`.

### Postgres roles tied to networks
pg_hba.conf can only match addresses, so the networks Postgres joins get fixed subnets
(10.213.x, outside Docker's default pools 172.17-31.x and 192.168.x, so Docker never gives them
to another project). They are set once in `.env` and used both by compose (`ipam`) and by
`infra/postgres/hba/start.sh`, which renders pg_hba.conf at every start and then runs the official
entrypoint with `-c hba_file=...`. The data directory's own pg_hba.conf is ignored.

Migration 0005 creates:
- `responder_read`: `pg_read_all_stats` (sessions, query text, locks of every role), no table
  privileges. inspect-db only.
- `responder_signal`: `pg_signal_backend`, and also `pg_read_all_stats`. Deviation from the plan
  "pg_signal_backend, nothing else": without stats privileges Postgres returns NULL `state` and
  `backend_start` for other roles' sessions, and the executor must re-check exactly those before
  terminating. Postgres itself refuses to let it signal superuser sessions. executor-db only.
- `flag_writer`: select/update on `feature_flags`, insert on `feature_flag_changes` and usage on
  its sequence (the audit trigger is not SECURITY DEFINER, so it inserts as the caller).
  executor-db only.
- `responder_read` and `responder_signal` get `pg_use_reserved_connections`. In the connection
  exhaustion scenarios apps fill every normal slot, which is exactly when the inspector and
  pg_terminate are needed. Connection limits (2, 1) keep them inside the 5 reserved slots together
  with the exporter, so the app budget does not change.

### Deployer
- `POST /deploy|/config|/scale` require `X-Deployer-Token` (hmac.compare_digest; no token
  configured = every write refused). GET stays open.
- `GET /images?service=` lists local `incident-lab/<service>` tags (proxy allowlist gains
  `GET /images/json`).
- `GET /migrations?service=&from=&to=` reads `schema_migrations` (what was really applied) for
  release migrations in (lower, upper] of the two tags. Reading the images' `/app/migrations`
  would need a throwaway container; the applied set is also the more accurate answer to "would a
  rollback run against a schema it does not know".
- The proxy was renamed `socket-proxy-deploy` to match `socket-proxy-exec` (Part C).

### Secrets
`.env` keeps only non-secret settings. `make secrets` writes `secrets/host.env` (all secrets,
host only, never mounted) and one `secrets/<container>.env` per container with only what it
needs, used through compose `env_file:`. On the first run it carried over the values still in
`.env`, so existing volumes kept working without a reset; new secrets are random. Values in
`host.env` are never changed by a rerun. Changing a DB password later needs `ALTER ROLE` too
(migrations run once).

### Trade-offs
- Prometheus stays on `backend` to scrape, so app services can reach its HTTP API (query only;
  the admin API is not enabled).
- Published services have outbound internet through their edge network (as in Phase 3).
- `local trust` in pg_hba: anyone who can `docker exec` into Postgres is superuser. That is the
  host's operator; the responder has no Docker access.

## Part B: read gateway and inspector

### read-gateway: nginx as an allowlist
- Official `nginx:1.30.8-alpine3.24` (newest stable), run as uid 101 with our own config. The
  nginx-maintained unprivileged image lagged behind (1.30.6), and the official image works as
  non-root once pid and temp paths point at a tmpfs.
- Every allowed path is an exact `location` with a fixed upstream URI (`proxy_pass
  http://$upstream/api/v1/query$is_args$args`), never a prefix that forwards the client's path.
  Matching happens on nginx's normalised URI, so `..`, `//` and `%2F` tricks end in the 403
  catch-all. GET only (`limit_except GET`); HEAD comes with GET.
- Upstreams are variables with Docker's resolver, so nginx starts even when an upstream is down
  and finds a recreated container again.
- The webhook needs a source restriction, and nginx can only match addresses, so `obs` got a fixed
  subnet too (`OBS_SUBNET`). Alertmanager's posts arrive from it; the responder network cannot
  post (403).
- No metrics: an nginx exporter would be a new dependency. read-gateway is treated like the other
  infrastructure images; its JSON access log is in Loki.
- Query strings are not in the access log, so the responder's searches do not end up in the logs
  everyone reads (and cannot trip `make check-no-leaks`). Refused requests are in the error log
  with the full request line.
- All Prometheus reads, including `ALERTS{...}` for the current alerts, go through `/query`;
  `/api/v1/alerts`, `/rules`, `/targets` and `/status/*` are refused (they reveal configuration
  the responder does not need). Loki returns 400 when an instant query spans more than 500 series;
  aggregate (`sum(count_over_time(...))`).

### inspector
- FastAPI on `common.create_app` (JSON logs, metrics, build_info), the shared `common.db` helper
  with `application_name=inspector`, pool of 1 (role limit 2). Each query runs in a read-only
  transaction with `statement_timeout` 5s. The queries are constants; the two inputs are
  validated (application_name pattern and length, min_seconds 1-86400) and bound as parameters.
- On `inspect-db` and `obs`: obs lets read-gateway reach it and Prometheus scrape it (job
  `tooling`, not `services`, so no SLO or ServiceDown alerts) without a third network. Everything
  on obs could reach it; it is read-only.
- `make check-no-leaks` now scans its views too (session query text is something the agent sees).

### Files
`docker-compose.responder.yml` holds the responder side (read-gateway, inspector; Parts C-E add
the executor, its socket proxy and the responder). The Makefile, CI and verify-scenario pass it.
