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
