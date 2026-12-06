# Risky rollback (schema changes)

> DRAFT - to be verified in drills

A release that applied a database migration misbehaves. Rolling it back puts old code on the new
schema, which can be worse than the current state (old code may no longer read or write).

## Signs
- Errors after a deploy whose history entry lists `migrations`.
- Errors mention columns or response fields (`UndefinedColumnError`, response validation errors).

## Investigate
- `make deploys s=<svc> since=6h`: the deploy entry and its migrations; release migrations are
  also recorded in `schema_migrations` (`<service>/<release>/<file>`).
- What fails: `sum by (route, method, status) (rate(http_requests_total{service="<svc>"}[5m]))`;
  are writes failing or only reads?
- Error details: `{service="<svc>", level="error"} | json`.
- psql: `\d <table>` to see the current schema; compare with what the previous release expects
  (its errors after a rollback would name the missing column).

## Mitigate
- Do not roll back while the migration is in place unless you know the previous release works
  with the new schema.
- If part of the service still works (e.g. writes), keep it running and reduce the impact rather
  than making it fail completely.

## Escalate when
- Always: escalate to the owning team and on-call-db. The fix is a forward fix, or a coordinated
  schema revert followed by the rollback, done by people who own the schema.
