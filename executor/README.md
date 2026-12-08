# executor

The allowlisted action executor (FastAPI, port 8092). It is the only way the responder changes
anything, and it needs a human-signed, single-use approval token tied to the exact action.
Phase 4 Part C; design in docs/decisions/0006-responder-and-executor.md, reachability in
docs/security.md.

## API

| Method | Path | |
|---|---|---|
| POST | `/actions/restart` | `{incident_id, service}`: start the service's containers if stopped, otherwise restart them one at a time; wait up to 60 s for each to be healthy |
| POST | `/actions/rollback` | `{incident_id, service, tag}`: deploy an older tag through the deployer |
| POST | `/actions/scale` | `{incident_id, service, replicas}` |
| POST | `/actions/set_config` | `{incident_id, service, key, value}` |
| POST | `/actions/toggle_flag` | `{incident_id, flag, enabled}` (role `flag_writer`, actor `executor`) |
| POST | `/actions/pg_terminate` | `{incident_id, pid, expected_application_name, expected_backend_start}` or `{incident_id, filter: {application_name, state, min_age_seconds, max_count}}` (role `responder_signal`) |
| GET | `/audit?incident_id=&limit=` | audit rows, newest first |
| GET | `/audit/verify` | recompute the hash chain |

- **Real calls** need the headers `Authorization: Bearer <token>` and `X-Responder-Id: <id>`.
  The token comes from `make approve`.
- **`?dry_run=true`** runs gate steps 4–6 without a token and changes nothing.
  - The reply shows the live checks (for example the sessions `pg_terminate` would end, or the
    pool budget arithmetic) and the `params_hash` the token must carry.
- **Replies:** `200` executed or dry run; `502` failed, meaning the action ran but the target
  did not end up in the wanted state. Refusals return their gate status (see below).

## The gate, in this order

Every attempt is audited, whether allowed or refused.

| Step | Check | Refused with |
|---|---|---|
| 1 | Ed25519 (EdDSA) signature valid, not expired, lifetime ≤ 300 s, claims well-formed; `X-Responder-Id` present | 401 |
| 2 | `sha256(canonical {action, params, incident_id})` equals the token's `params_hash`; the claims `action` and `incident_id` match the call | 403 |
| 3 | `jti` unused. It is used up in the same SQLite transaction as the `approved` audit row, before anything runs. | 409 |
| 4 | Request model (`extra="forbid"`, strict types) and `catalog/policy.yaml` | 422 |
| 5 | Rate limits, a sliding window over executed and failed audit rows | 429 |
| 5 | Per-target lock (non-blocking) | 423 |
| 6 | Live preconditions, checked while holding the lock | 409 |

- **Canonical JSON** is `json.dumps(sort_keys=True, separators=(",", ":"))`, implemented in
  `executor/canonical.py`. `params` is the request body without `incident_id`.
- **A token is used up at step 3.** If a later step refuses the action, the approver has to sign
  again.
- **Lock keys:**
  - The service name.
  - `pg_terminate` uses the application name, which equals the service name, so terminating
    orders sessions and rolling back orders never overlap.
  - `toggle_flag` uses the flag's owner service.
- **Step 6 checks per action:**
  - `rollback`: the tag exists locally, is older than the running tag, and appears in the deploy
    history; and there is no release migration between the two tags. Otherwise 409
    "requires escalation".
  - `scale`, and `set_config` of `DB_POOL_MAX`: replicas × the live `DB_POOL_MAX`, summed over
    services, must stay within `postgres.pool_budget` in `catalog/services.yaml`. A change that
    lowers the total is always allowed.
  - `set_config` of `DB_POOL_MIN`/`DB_POOL_MAX`: `DB_POOL_MIN` must stay ≤ `DB_POOL_MAX`, using
    the live values.
  - `toggle_flag`: the flag exists in the catalog and in the database.
  - `pg_terminate`: re-reads `pg_stat_activity`.
    - pid mode: the pid must still have the expected application name and `backend_start`. The
      comparison is to the second if no fractional seconds are given, which matches the
      inspector's output.
    - Protected sessions are never terminated: superusers, non-client backends, roles
      `monitoring`, `flag_writer`, `postgres` and `responder_*`, and application names
      `executor`, `inspector`, `postgres_exporter` and `responder*`. Only role `app_rw` may be
      terminated.
    - filter mode: allowed states only, at least `min_age_seconds` in that state, oldest first,
      at most `max_count` sessions.
    - The terminate statement matches pid, `backend_start` and application name together, so a
      reused pid is never hit.

## How actions run

- **Docker:** through `socket-proxy-exec` (wollomatic). It allows only
  `GET /containers/json`, plus `GET /containers/<name>/json` and
  `POST /containers/<name>/restart|start` for container names of gateway, orders, inventory,
  payments, notifier and redis.
- **Deployer:** `rollback`, `scale` and `set_config` go through the deployer with
  `X-Deployer-Token`, actor `executor`, and the message
  `incident <id>: <what> (approved by <approver>, via executor)`.
- **Postgres:** one short-lived connection at a time per role; statement timeout 5 s.
- No shell anywhere, and every outgoing call has a timeout.

## Audit log

- **Storage:** SQLite at `/data/audit.db` on the volume `executor_data`. Columns: `id`, `ts`,
  `incident_id`, `action`, `params_json`, `responder_id`, `approver`, `jti`, `decision`,
  `reason`, `result`, `before_json`, `after_json`, `prev_hash`, `hash`.
- **Decisions:** `refused`, `approved`, `executed`, `failed`, `dry_run`.
- **Hash chain:** `hash = sha256(prev_hash + canonical(row without prev_hash and hash))`. The
  first `prev_hash` is 64 zeros.
- **Append-only:** triggers abort any UPDATE or DELETE.
- **Outside copy:** every row is also logged to stdout as one JSON line (`data.audit`, with the
  hash), so Loki holds a copy:

  ```
  {service="executor"} |= "audit"
  ```

## Configuration

- **Policy:** `catalog/policy.yaml`, mounted read-only. It is validated by `make lint`; an
  invalid policy stops the executor at start.
- **Secrets** (`secrets/executor.env`): `DEPLOYER_WRITE_TOKEN`, `SIGNAL_DATABASE_URL`
  (`responder_signal`), `FLAG_DATABASE_URL` (`flag_writer`).
- **Approver key:** `/run/approver/approver.pub`, mounted from `secrets/approver/public/`. It is
  re-read whenever the file changes. Without it, every real call gets 401.
- **Metrics:** `executor_actions_total{action,decision}` on port 9000, scraped as job `tooling`
  over the network `exec-metrics`.
- **Single process, single replica:** the per-target locks live in memory.

## Tests

`make test` runs pytest on `executor/tests/`, covering:

- tokens and canonical hashing
- policy validation
- the gate through the HTTP API, with faked actions
- rate limits and locks
- `pg_terminate` protection and filters
- the audit chain and its triggers
