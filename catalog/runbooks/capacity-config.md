# Capacity configuration

> DRAFT - to be verified in drills

The configured capacity of a component exceeds what a shared resource can give: replicas x pool
size above the database connection budget, limits set too high or too low, or host resources
(disk) running out.

## Signs
- `PostgresConnectionsHigh` right after a scale or a pool-size config change.
- New replicas fail to start or are unhealthy; errors such as "too many clients" in every service.
- `DiskAlmostFull` for the host.

## Investigate
- Recent scale and config changes: `make deploys since=2h` (kind `scale` and `config`).
- Connections per application against the budget in catalog/services.yaml:
  `sum by (application_name) (pg_stat_activity_count{backend_type="client backend"})` and
  `max(pg_settings_max_connections)`.
- Configured pool size per service: `db_pool_max` (note: Prometheus scrapes one replica per
  service; multiply by the replica count from the change history).
- Disk: `node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"}`.

## Mitigate
- Bring the total back within the budget: scale the service back down, or lower its pool size
  to the catalog value.
- Do not raise max_connections as a quick fix (memory per connection, and the budget is shared).

## Escalate when
- More capacity is really needed (sustained traffic growth): escalate to platform and on-call-db
  to resize the database and budget.
- Disk keeps filling after cleanup: escalate to platform.
