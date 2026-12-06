# 0004: Fault flags and feature flags (Phase 3, Part A)

## Context
Phase 3 needs failures that can be switched on at runtime and look exactly like real bugs to
anything that only sees Prometheus, Loki, the deploy history and the catalog. It also needs real
product feature flags, because a flag flip is a common cause of real incidents.

## Decisions

### Fault flags: an internal control port, not part of the app
- `services/common/common/control.py` runs a stdlib `ThreadingHTTPServer` on port 9001 in a
  daemon thread (the same pattern prometheus_client uses for port 9000). It does not go through
  FastAPI, so it produces no metrics and no access logs; `log_message` and `handle_error` are
  silenced so nothing reaches stdout/stderr either.
- Auth: header `X-Control-Token`, compared with `hmac.compare_digest` to env `CONTROL_TOKEN`.
  Without a token the server does not start. The spec called it CHAOS_TOKEN; the name was made
  neutral because it sits in every service's environment, where deploy tooling could show it.
- Not published, not in `EXPOSE`, not in the catalog. Only the tooling that injects failures
  (Part C) holds the token. There is no network-level isolation beyond the internal network.
- Flags live in process memory: a restart clears them. Each service registers the flags it
  supports with default params; unknown flags and wrongly typed params are rejected.
- mock-provider's runtime latency/error-rate config moved from the public `/admin/config` to the
  control port (`GET/POST :9001/admin/config`). On the public port it appeared in access logs,
  metrics and a log line, which would reveal provider-side changes.

### The flags and how each one looks from outside
| Flag | Where | Mechanism | Visible effect |
|---|---|---|---|
| `leak_memory {bytes_per_request}` | inventory `cache.py` | each cache get/invalidate appends to a never-trimmed in-process list (bytes really written, so resident) | RSS climbs, MemoryGrowth, cgroup OOM kill (exit 137), restart |
| `leak_conn_on_error {probability}` | common `db.connection()` | when an exception leaves the block, the connection is detached from the pool without being closed | idle sessions of that service pile up in Postgres past its pool max, then `TooManyConnectionsError` for everyone who needs a new connection |
| `block_event_loop {ms_per_request}` | common middleware (non-probe requests) | synchronous sha256 work on the loop thread | latency on every route, `event_loop_lag_seconds` |
| `stuck_consumer` | notifier worker | worker stops taking jobs; the process stays healthy | queue grows, no jobs processed, NotifierStalled, QueueBacklog |
| `poison_job_crash` | notifier | enqueues one job in an old positional format; a real bug in the worker's error handler crashes the worker on it | identical traceback on every start, restarts, queue grows |

### Connection leak beyond the pool
asyncpg caps a pool at `max_size`, so a plain "never released" leak stays inside one service's
pool and Postgres never runs out. To get the realistic cascade (one service's leak exhausting
`max_connections` and breaking others), the leaky path frees the pool slot but keeps the server
session open. This uses asyncpg 0.32 internals (`PoolConnectionHolder._con` / `_release()`,
`Connection._pool_holder`), acceptable because asyncpg is pinned in uv.lock.

orders' final step was restructured so a failed payment raises `PaymentFailed` out of a
`db.connection()` block (caught by the caller, response unchanged: 201 `payment_failed`). That
gives provider errors an exception path through the DB helper.

### Notifier: reliable queue and fail-fast
- `BLMOVE notifications -> notifications:processing`, `LREM` when done; jobs left in
  `processing` are requeued at the head of the queue on startup. Without this a crash would lose
  the job instead of crash-looping on it.
- If the worker task dies, the process logs the traceback and exits with code 1 so Docker
  restarts it (before, a dead worker only made `/ready` fail, which Docker does not act on).
- The poison job stays in Redis, so the crash loop survives restarts and clearing the flag.
  Recovery: remove it from `notifications:processing` (redis-cli `LREM`).

### Feature flags
- Tables `feature_flags` and `feature_flag_changes` (migration 0003). A Postgres trigger writes
  every insert/update/delete to the audit table, so a psql change is audited too. Actor is
  `current_setting('app.actor')` when set (`set local app.actor = 'ci-pipeline'`), otherwise the
  DB user.
- `common/features.py`: `await features.enabled(name)`, whole table cached for 5s, last known
  values kept if the DB is unreachable, unknown flags are off.
- Seeded flag: `gift_cards_enabled` (off). Read by payments from 1.1.0 (Part B).

### MemoryGrowth now uses RSS
`container_memory_working_set_bytes` includes reclaimable kernel slab (mostly dentries, likely
from the `python -c` healthcheck spawning a process every 5s). On long-running containers it
sat at ~92% of the 256 MiB limit while process RSS was ~60 MiB, which made the old rule's
"> 50% of limit" guard always true. The alert and the memory panels now use
`container_memory_rss`; window 15m -> 10m, guard 0.5 -> 0.4, `for` 5m -> 2m, so a leak that OOMs
in ~12 minutes alerts ~6 minutes after it starts (promtool test included).
