# Internal dependency down

> DRAFT - to be verified in drills

An internal dependency (Redis, Postgres, or an internal service) is stopped or unreachable;
every service that uses it degrades.

## Signs
- `RedisDown`, `ServiceDown`, or `pg_up == 0`.
- Several services log connection errors to the same host at the same time.
- Side effects: cache misses go to the database, queue producers fail, workers stop consuming.

## Investigate
- Which dependency: `redis_up`, `pg_up`, `up{job="services"}`, and the target of failing calls:
  `sum by (service, target, status) (rate(http_client_requests_total{status!~"2.."}[5m]))`.
- Logs: `{level=~"error|warning"} |~ "(?i)connection.*(refused|reset|closed)|name or service not known"`.
- Cache and queue effects: `sum by (result) (rate(cache_requests_total[5m]))`,
  `redis_key_size{key="notifications"}`, `last_job_processed_timestamp_seconds`.
- Container state: `docker compose ps` (stopped, restarting, paused).

## Mitigate
- Start or unpause the dependency (`docker compose start <name>`); check it becomes healthy.
- Clients reconnect on their own; restart a client only if it stays unhealthy after the
  dependency is back.

## Escalate when
- The dependency does not stay up (crashes, data errors): escalate to platform (Redis) or
  on-call-db (Postgres).
