# DB connection exhaustion

> DRAFT - to be verified in drills

Postgres runs out of connection slots (max_connections 100, 5 reserved for monitoring). Usually
one client holds far more sessions than its pool should allow, for example because connections
are not returned on some code path, and every service then fails to open new connections.

## Signs
- `PostgresConnectionsHigh`; `DBPoolSaturated` for one or more services.
- Errors in several services at once, including services that did nothing wrong: logs show
  `TooManyConnectionsError` / "too many clients" / "remaining connection slots are reserved".
- The first service to show errors is often a victim, not the cause.

## Investigate
- Who holds the sessions:
  `sum by (application_name, state) (pg_stat_activity_count{backend_type="client backend"})`.
  Compare each application with its pool max in catalog/services.yaml (the budget is 33 of 100).
  Many `idle` sessions for one application, above its pool max, point to connections that left
  the pool.
- Growth over time: `sum by (application_name) (pg_stat_activity_count{backend_type="client backend"})`
  over 1h; a steady climb correlates with the leaking code path (e.g. a failing request type).
- Pool view of each service: `db_pool_in_use`, `db_pool_idle`, `db_pool_max`, `db_pool_waiting`,
  `increase(db_pool_acquire_timeouts_total[5m])`.
- What changed for the application holding the sessions: `make deploys s=<svc> since=6h`.
- Which requests fail in that service: `sum by (route, status) (rate(http_requests_total{service="<svc>"}[5m]))`
  and its outgoing call errors `http_client_requests_total{service="<svc>", status!~"2.."}`.
- psql (admin user; superuser slots stay free):
  `select application_name, state, count(*), max(now() - state_change) from pg_stat_activity group by 1, 2 order by 3 desc;`

## Mitigate
- Fix the cause in the application that holds the sessions: roll back its release if the climb
  started with a deploy. A restart of that application closes its sessions (this alone only buys
  time if the code still leaks).
- Terminate the idle sessions of that application if they remain:
  `select pg_terminate_backend(pid) from pg_stat_activity where application_name = '<svc>' and state = 'idle';`
- Do not restart the victim services, and do not raise max_connections or pool sizes.

## Escalate when
- Sessions climb again after a restart and there is no change to roll back: escalate to the
  owning team with the leak rate (sessions/min) and what request type correlates with it.
- Monitoring itself cannot connect: escalate to on-call-db.
