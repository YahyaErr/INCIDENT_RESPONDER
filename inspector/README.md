# inspector

Fixed, read-only views of Postgres sessions and locks for the responder, reached only through the
read gateway (`/db/*`). Connects as `responder_read` (pg_read_all_stats, no table access; pg_hba
allows it only from the `inspect-db` network). No endpoint accepts SQL; every query is a constant
with bound, validated parameters, run in a read-only transaction with a 5s statement timeout.

| Endpoint | Returns |
|---|---|
| `GET /db/sessions` | client sessions grouped by application_name and state: count, max transaction age, max time in state, max session age |
| `GET /db/sessions/detail?application_name=` | pid, role, state, backend_start, xact_start, state_change, wait event, query (200 chars); max 200 rows |
| `GET /db/locks` | blocked sessions with `pg_blocking_pids` and what the blockers are doing |
| `GET /db/long-transactions?min_seconds=30` | transactions open longer than min_seconds (1-86400) |

Networks: `inspect-db` (Postgres) and `obs` (read-gateway, Prometheus scrape job `tooling`).
Pool of 1 connection (role limit 2); may use Postgres' reserved slots, so it still works when apps
have exhausted `max_connections`.
