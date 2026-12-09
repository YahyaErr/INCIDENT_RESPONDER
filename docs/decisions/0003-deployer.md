# 0003: Release variants and the deployer (Phase 3, Part B)

## Release variants
Every image is built from the same source tree. The `SERVICE_VERSION` build arg (= the image
tag) selects which changes a release contains through `common/release.py`: each service keeps
release notes `{version: {change, ...}}` and asks `release.includes(NOTES, "change")`. Nothing
is switched by environment variables, so a variant looks like any other release (its
`build_info{version}` is the tag). `make images` builds them all.

| Image | Change | Effect |
|---|---|---|
| payments 1.0.1 | refund code reads `refunded_amount`, a column that was never migrated | `KeyError` -> 500 on POST /refund |
| payments 1.0.2 | settings expect `PROVIDER_BASE_URL` | pydantic `ValidationError` at import, crash loop |
| payments 1.1.0 | POST /gift-cards behind `gift_cards_enabled` | 404 while off; `Decimal * float` `TypeError` -> 500 when on |
| inventory 1.0.1 | GET /stock warms the cache for 200 related products, each with its own connection, transaction and three queries (N+1) | p95 ~0.3s under load (SLO 0.15), no errors |
| inventory 1.0.2 | the cache's recent-keys list is always on | ~20 MiB/min growth at 20 rps, OOM in ~10 min |
| inventory 1.0.3 | no behaviour change | decoy |
| orders 1.0.1 | connection handed off (detached from the pool, left open) on the payment-failure path | idle orders sessions fill `max_connections` |
| orders 1.1.0 | ships migration `orders/1.1.0/0001` renaming `orders.customer_id` to `customer_ref` | 1.1.0 fails GET /orders/{id} (`ResponseValidationError`); rolling back to 1.0.0 breaks POST /orders (`UndefinedColumnError`) |

Release migrations live in `services/orders/migrations/<release>/` and ship in the image at
`/app/migrations`; baseline migrations stay in `infra/postgres/migrations` (migrate job).

## Deployer
- FastAPI service in `deployer/` (uv workspace member), on `common.create_app` (JSON logs,
  /health, /ready). Published on 127.0.0.1:8091 only. Compose file: `docker-compose.tooling.yml`.
- `POST /deploy`, `POST /config`, `POST /scale`, `GET /deploys?service=&since=`.
- Recreate, per replica: inspect the old container, create the replacement (same labels, host
  config, healthcheck and network aliases; env = the old container's env minus its image's env,
  plus the change), read `/app/migrations` from the created container with the archive API and
  apply new ones (admin DB role, one transaction per file, recorded in `schema_migrations` as
  `<service>/<release>/<file>`), stop and rename the old one, start the new one, wait up to 60s
  for health, remove the old one. A bad release stays deployed (as a real pipeline would leave
  it); the history records the health it reached (`healthy`, `restarting`, `unhealthy`).
- Compose labels are kept so Alloy, cAdvisor and `docker compose ps` still see the service;
  `com.docker.compose.config-hash` is set to `deployer`, so `make up` recreates diverged
  containers from the compose definition (the baseline tags in .env). `make load` uses
  `--no-deps` so it never touches app containers.
- Scaling adds `<project>-<service>-<n>` containers that share the service's DNS alias (Docker
  round-robins); the gateway cannot be scaled (published port). Prometheus scrapes one replica
  per service (static target); Postgres sees all of them.
- History: SQLite on the `deployer_data` volume, so it survives Postgres problems.
  `GET /deploys` also merges `feature_flag_changes` from Postgres; if that read fails the
  response says so in `notes` and still returns the deployer's own history.
- Secrets: config diffs mask values of keys matching PASSWORD/SECRET/TOKEN/KEY and the password
  part of URLs. The full environment is never returned.

## Docker access: wollomatic/socket-proxy 1.14.0
Chosen over tecnativa/docker-socket-proxy because it allows requests by regex per HTTP method,
so the deployer gets exactly the calls it makes (tecnativa grants whole API sections, and its
CONTAINERS+POST would also allow `POST /containers/{id}/exec`).

| Method | Allowed paths | Why |
|---|---|---|
| GET | `/_ping` | readiness |
| GET | `/containers/json`, `/containers/{id}/json` | find and inspect a service's containers |
| GET | `/containers/{id}/archive` | read `/app/migrations` from a created container |
| GET | `/images/{ref}/json` | check a tag exists; image env (to separate compose env) |
| POST | `/containers/create`, `/containers/{id}/start`, `/stop`, `/rename` | recreate and scale |
| DELETE | `/containers/{id}` | remove the old container / extra replicas |

Everything else is refused with 403: exec, kill, image pull/build, volumes, networks, system
calls. `-allowbindmountfrom=/nonexistent` rejects creates with bind mounts, `-allowfrom=deployer`
rejects other clients, and the proxy sits on an internal network shared only with the deployer.
The proxy runs as uid 0 (the socket is root:docker 0660) with all capabilities dropped, a
read-only filesystem and no-new-privileges.

Residual risk: create + start can still run any local image with any non-bind-mount host
config (e.g. privileged). Acceptable for a local sandbox; the agent never reaches the deployer
directly (Phase 4 puts the executor allowlist in front of it).

## Database roles (from Part A findings)
- Services connect as `app_rw` (DML only, migration 0004), no longer as the superuser. With the
  superuser, apps also consumed the 3 superuser-reserved slots, so during connection exhaustion
  nobody could psql in to investigate.
- `reserved_connections=5` with `pg_use_reserved_connections` granted to `monitoring`: the
  exporter keeps its connection when apps exhaust `max_connections`, so the DB dashboards and
  PostgresConnectionsHigh keep working during the incident.
- Pools recycle connections after 2000 queries (`DB_POOL_MAX_QUERIES`). With a full database,
  services that need to reopen a connection get `TooManyConnectionsError`, so a leak in one
  service degrades the others within minutes (as it would with any pool lifetime setting).
