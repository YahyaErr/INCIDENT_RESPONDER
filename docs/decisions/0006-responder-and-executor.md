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

## Part C: action executor

### Shape
- `executor/` (FastAPI on `common.create_app`), port 8092, one process and one replica, so the
  per-target locks can live in memory. It is published on 127.0.0.1:8092 through its own
  `edge-executor` network, for debugging and for `make approve`'s dry run on the host only.
- Networks:
  - `responder`: its clients.
  - `control`: the deployer.
  - `exec-docker`: its socket proxy.
  - `executor-db`: Postgres, as `responder_signal` and `flag_writer`.
  - `exec-metrics`: shared only with Prometheus, so the executor is not put on `obs`.
- The gate order follows the spec exactly (see `executor/README.md`). Every attempt writes an
  audit row: a dry run, a 401 or a 404 just as much as an executed action.

### Decisions
- **The jti is used up at step 3, before policy.** A token later refused at steps 4–6 cannot be
  reused; the approver signs again. This is the spec's order, and it means a refused token never
  becomes "half spent".
- **Dry runs** run steps 4–6, but only test the lock instead of taking it. A responder's dry run
  can therefore never make a human-approved real call fail with 423, which would burn its token.
- **Rate limits** count `executed` and `failed` rows only: refusals and dry runs are not changes.
  - Limits are per target (service, or flag for `toggle_flag`). `pg_terminate` is limited per
    action, and there is a global cap of 10 per 10 minutes.
  - A third restart of one service within 30 minutes returns 429.
- **Lock keys:** the service name. `pg_terminate` uses the application name (which equals the
  service name) and `toggle_flag` uses the flag's owner service, so "roll back orders" and
  "terminate orders sessions" cannot overlap.
- **Rollback** only goes to an older tag. The tag must exist locally and appear in a succeeded
  deploy (as from or to), and `/migrations` between the two tags must be empty. Otherwise 409
  "requires escalation".
- **Pool budget:** `postgres.pool_budget: 80` in `catalog/services.yaml`
  (100 − 5 reserved − 3 superuser − 12 headroom).
  - `scale`, and `set_config` of `DB_POOL_MAX`, must keep the sum of replicas × the live
    `DB_POOL_MAX` (read from container env) within the budget.
  - A change that lowers the total is always allowed: it is the way back under budget.
  - `DB_POOL_MIN` ≤ `DB_POOL_MAX` is checked live too: lowering 30/20 to 10/2 needs
    `DB_POOL_MIN` first, because asyncpg refuses min > max.
- **`pg_terminate`:**
  - Only role `app_rw` may be terminated (allowlist).
  - Superusers, non-client backends, `monitoring`, `flag_writer`, `postgres`, `responder_*`, and
    application names `executor`, `inspector`, `postgres_exporter` and `responder*` are always
    protected (denylist on top).
  - pid mode accepts `expected_backend_start` to the second, the inspector's precision.
  - The terminate statement re-matches pid, `backend_start` and application name, so a reused
    pid is never hit. `pg_terminate_backend(pid, 5000)` waits for the backend to exit.
- **socket-proxy-exec:**
  - wollomatic/socket-proxy 1.14.0, the same image as the deployer's proxy, with
    `-allowfrom=executor`.
  - Container names are part of the regex (`<project>-(gateway|orders|inventory|payments|notifier|redis)-<n>`),
    so even a gate bug could not restart Postgres, the deployer or the executor.
  - The executor therefore addresses containers by name, never by ID.
  - wollomatic was chosen over tecnativa/linuxserver because those only switch whole API
    sections on or off (`CONTAINERS=1`, `POST=1`), which would allow create and delete too.
- **Audit:**
  - `hash = sha256(prev_hash + canonical(row without prev_hash and hash))`, with `id` included.
  - Triggers RAISE on UPDATE and DELETE.
  - A partial unique index on `jti` where `decision = 'approved'` makes "check and use up" a
    single `BEGIN IMMEDIATE` transaction.
  - Each row is also one JSON line on stdout (with its hash). Loki's copy detects rows cut off the
    end of the file, which the chain alone cannot.
- **The approver public key** is re-read whenever the file changes, so `make keys` needs no
  executor restart. Without the key, every real call is 401 and dry runs still work.
  - Only `secrets/approver/public/` is mounted.
  - Docker would otherwise create a missing single-file mount source as a root-owned directory,
    so `make secrets` creates the directory.
- **New dependencies** (approved):
  - `pyjwt[crypto]` 2.15.1, with cryptography 51.0.1 pinned.
  - pyyaml 6.0.4, already used by chaos.
  - pytest 9.2.0 as a dev dependency group.

### Checked on the live stack
- From inside the executor, socket-proxy-exec answered:
  - 200 to list and to inspect orders.
  - 403 to inspect or restart postgres, the deployer or the executor; stop; kill; create; exec;
    images; ping; info; logs; update; networks; volumes; and a `..` path.
  - 405 to DELETE.
- A real signed restart of notifier was executed, its replay returned 409, and wrong params 403.
- toggle_flag ran as `flag_writer`. set_config went through the deployer and appears in its
  history with actor `executor`.
- `pg_terminate` in filter mode terminated an `app_rw` idle-in-transaction session and skipped a
  superuser session with the same application name.
- `/audit/verify` reported a valid chain, the audit lines are in Loki, and
  `executor_actions_total` is in Prometheus.

## Part D: approver keys and make approve

- `make keys` (`scripts/keys.py`): Ed25519 pair. Private key `secrets/approver/approver.key`
  (600 in a 700 folder), public key in its own folder `secrets/approver/public/` (755/644) because
  that folder is what the executor mounts: a folder mount keeps the private key out of every
  container by construction and lets an atomic file replace (rotation) show up inside the
  container (a single-file bind mount would keep the old inode). Existing pairs are kept unless
  `force=1`.
- `make approve` (`scripts/approve.py`, host, executor's uv environment for pyjwt and the shared
  `executor/canonical.py`): dry run first and no signature when it is refused; params_hash
  cross-check with the executor; summary and `Approve? [y/N]` read from `/dev/tty`, so piping
  `yes` into it does nothing and there is no non-interactive mode; the token is the only stdout
  line (`T=$(make -s approve ...)`); the 5 minutes start at the approval. Make passes the values
  through the environment (target-specific exports), so JSON params need no shell re-quoting.
- `secrets/approver/issued.jsonl` records issued jtis (never tokens): tokens issued and never
  used, or used for something refused, can be matched with the executor's audit log.
- Unencrypted private key: protected by file permissions; whoever controls the host account is
  the approver in this sandbox. A passphrase or a hardware key is the production answer.
- Checked: `make keys` replaced the Part C throwaway key; a token signed with the throwaway key
  is refused (401 signature); refused dry runs (postgres restart 422, same-tag rollback 409) end
  without a prompt; bad input exits 2; with no terminal, the summary is shown and no token is
  issued. A real approval needs the human at the prompt.

## Part E: responder container, isolation check, live gate test

- **Image**: python 3.12 alpine with one stdlib-only file (`responder/tools.py`); the six commands
  are symlinks dispatching on argv[0]. No curl/jq, no pip at runtime, ~74 MB. Non-root (10002),
  read-only, no capabilities, no-new-privileges, `init: true` with an idle `sleep` so
  `make responder-shell` can exec into it.
- **alerts** reads Prometheus `ALERTS`/`ALERTS_FOR_STATE` through the gateway: the Alertmanager API
  stays unreachable (silences are a write).
- **act** prints the exact `make approve ...` line (shell-quoted with shlex) after a dry run, and
  the `act ... --token <token>` line to use next. Exit status non-zero on any refusal.
- **Host reachability**: internal networks still give the host an address on the bridge; a host
  service on 0.0.0.0 was reachable from the responder. Fixed with `inhibit_ipv4` on the
  `responder` network (security.md, "Internal networks and the host"). The isolation check now
  probes every host address x every host listening port.
- **Isolation check split**: the script runs inside the responder; the host part checks its Docker
  config and compares its env with the real secret values, which must never be sent into it.
  Probes run in parallel (unknown names take seconds to fail on an internal network).
- **test-executor tokens**: cases like an expired token, a token for an unknown service or for a
  rollback the dry run refuses cannot come from `make approve` (it refuses to sign a refused dry
  run). `make test-executor` lists the test tokens it needs and asks the human once on
  `/dev/tty`, signs them with the approver key for `test-executor-<time>`, logs their jtis, and
  makes every call from inside the responder against the production executor. One approval per
  run keeps the human in the loop while testing the real gate; a separate test executor with its
  own key was the alternative and would not test the production instance.
- **Drills by a non-human responder** use `make drill-done record=0`: resolved_when is checked and
  printed, eval/human_baseline.csv is left to humans.

### Regression found by verify-all: S13 depended on machine speed
verify-all passed 16/17. S13's slow inventory release (N+1 queries) reached p95 0.098s on this
host after it was freed of other workloads (0.185s when tuned in Phase 3), under the 0.15s SLO, so
HighLatencyP95 never fired. Not caused by Phase 4. The 1.0.1 prefetch now runs each related
product's reads on its own connection and transaction (a common unit-of-work-per-item N+1):
p95 ~0.33s, alert at 4:00 (limit 6m). The slowdown is still real database work, so it scales with
machine speed; the margin is now 2x the SLO instead of 1.2x.

### Found while resolving S01, S03 and S06 from the responder
- `make approve` refused on every real terminal: Python cannot open `/dev/tty` in mode `r+` (a
  terminal is not seekable). Unit tests only covered "no terminal". The prompt now opens separate
  read and write handles and is tested on a pseudo-terminal.
- S06, S07 and S16 could never meet `resolved_when`: it required every service's error ratio
  under 1%, but the scenarios set the provider to decline 5% of calls, so mock-provider stays
  near 5% and payments/gateway near 1% (refund 502s) even when healthy. The error part now covers
  only orders and inventory, which fail when connections run out and are untouched by declines.
- A drill left open for days made `drill-done` exceed Prometheus's 11,000 points per series;
  long ranges are now queried in chunks.
- For a drill run by the responder, approvals are easiest as
  `make -s approve ... > logs/token.txt` (the prompt still uses the terminal; logs/ is
  git-ignored); the token is single use, 5 minutes, for one exact action.
