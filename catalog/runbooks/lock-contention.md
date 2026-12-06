# Lock contention

> DRAFT - to be verified in drills

A session holds row or table locks for a long time (often a transaction left open, "idle in
transaction"), and requests that need the same rows block, fill their pools and time out.

## Signs
- `IdleInTransaction` for an application, often one that is not one of our services (a batch or
  reporting client).
- `HighLatencyP95`, `DBPoolSaturated`, then `HighErrorRate` for services writing the locked rows;
  CPU stays low (requests wait, they do not work).

## Investigate
- Oldest open transactions: `pg_stat_activity_max_tx_duration{state="idle in transaction"}` by
  `application_name`.
- Sessions waiting on locks: `sum by (application_name) (pg_stat_activity_count{wait_event_type="Lock"})`.
- Pools of the services involved: `db_pool_in_use / db_pool_max`, `db_pool_waiting`,
  `increase(db_pool_acquire_timeouts_total[5m])`.
- psql: who blocks whom
  `select pid, application_name, state, now() - xact_start as xact_age, pg_blocking_pids(pid) as blocked_by, left(query, 80) from pg_stat_activity where state <> 'idle' order by xact_start;`
- Timeouts in logs: `{service="<svc>", level="error"} |~ "(?i)timeout"`.

## Mitigate
- Terminate the blocking session: `select pg_terminate_backend(<pid>);` (the pid from
  `pg_blocking_pids`). Its transaction rolls back.
- Restarting the blocked services does not help while the lock holder is alive.

## Escalate when
- The blocking session belongs to one of our services (then it is a code defect): escalate to
  its owning team.
- The lock holder restarts and takes the locks again (a scheduled job): escalate to its owner and
  on-call-db.
