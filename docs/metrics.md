# Metrics reference

The agent's tools rely on these names. Change a name or label only together with the
recording rules, alert rules, dashboards and this file.

## Naming rules
- snake_case; counters end in `_total`; durations are in seconds and end in `_seconds`;
  sizes in bytes end in `_bytes`.
- Every application metric carries `service` (the compose service name).
- `route` is always the route TEMPLATE (`/orders/{order_id}`), never the raw path. The gateway's
  catch-all proxy reports `/api/<prefix>` or `/api/<prefix>/*`. Unmatched paths are `unmatched`.
- No unbounded label values: no ids, trace ids, raw paths or error messages in labels.
- Probe routes (`/health`, `/ready`) are recorded but excluded from all recording rules and SLIs.
- Application metrics are served on internal port 9000 (`/metrics`), never published to the host.

## Application metrics (services/common, every service)

| Name | Type | Labels | Meaning |
|---|---|---|---|
| `http_requests_total` | counter | service, route, method, status | HTTP requests served; status is the response code |
| `http_request_duration_seconds` | histogram | service, route, method | Server-side request duration. Buckets include the SLO edges 0.15/0.25/0.3 |
| `http_client_requests_total` | counter | service, target, status | Outgoing calls to `target` (a service name, or `mock-provider`); status is the HTTP code, `timeout` or `error` |
| `http_client_request_duration_seconds` | histogram | service, target | Outgoing call duration |
| `db_pool_max` | gauge | service | Configured pool max size (DB_POOL_MAX) |
| `db_pool_in_use` | gauge | service | Connections currently checked out of the pool |
| `db_pool_idle` | gauge | service | Open connections idle in the pool |
| `db_pool_waiting` | gauge | service | Acquires currently waiting for a connection (tracked in `db.connection()`) |
| `db_pool_acquire_duration_seconds` | histogram | service | Time to acquire a connection |
| `db_pool_acquire_timeouts_total` | counter | service | Acquires that hit DB_ACQUIRE_TIMEOUT |
| `event_loop_lag_seconds` | gauge | service | How late a 0.5s asyncio sleep woke up (last sample) |
| `build_info` | gauge | service, version | Always 1; `version` is SERVICE_VERSION. A version change = a deploy |
| `app_errors_total` | counter | service, type | Error-level log records; `type` is the exception class, or `error` if none |
| `process_*`, `python_gc_*` | various | (target labels) | prometheus_client defaults: RSS, CPU, open fds, `process_start_time_seconds`, GC |

DB metrics exist only in services with a database (orders, inventory, payments, notifier).

## Service-specific metrics

| Name | Type | Labels | Service | Meaning |
|---|---|---|---|---|
| `cache_requests_total` | counter | service, result (`hit`/`miss`/`error`) | inventory | Stock cache lookups |
| `queue_depth` | gauge | service | notifier | LLEN of `notifications`, sampled every 5s by the notifier |
| `jobs_processed_total` | counter | service, status (`ok`/`error`) | notifier | Notification jobs handled |
| `job_duration_seconds` | histogram | service | notifier | Time to handle one job |
| `last_job_processed_timestamp_seconds` | gauge | service | notifier | Unix time of the last successful job (starts at process start) |

## Agent metrics (responder:9000, Prometheus job `agent` via read-gateway /agent-metrics; service="agent")

| Name | Type | Labels | Meaning |
|---|---|---|---|
| `agent_incidents_total` | counter | service, outcome (`resolved`/`mitigated_and_escalated`/`escalated`) | Incidents closed |
| `agent_stage_duration_seconds` | histogram | service, stage (graph node) | Time spent in each node (await_approval excluded: it pauses) |
| `agent_tool_calls_total` | counter | service, tool, result (`ok`/`error`) | Read tool calls made by the model |
| `agent_llm_tokens_total` | counter | service, stage, kind (`input`/`output`) | Model tokens |
| `agent_llm_errors_total` | counter | service, stage, error (exception class) | Failed model calls, each attempt |
| `agent_open_incidents` | gauge | service | Incidents not closed (queued, open, awaiting approval) |

## Infrastructure metrics used by rules and dashboards

| Name | Source | Notes |
|---|---|---|
| `up{job="services", service}` | Prometheus | Scrape health of each app service |
| `up{job="tooling", service}` | Prometheus | Responder-side tooling (inspector, executor); same common metrics as the services, no SLOs |
| `executor_actions_total{service, action, decision}` | counter | Executor audit rows. action: restart, rollback, scale, set_config, toggle_flag, pg_terminate, unknown; decision: refused, approved, executed, failed, dry_run |
| `container_memory_rss{service}` | cAdvisor | Anonymous (resident) memory; what an OOM is about. Used by MemoryGrowth and the memory panels. `service` from the compose label (relabelled) |
| `container_memory_working_set_bytes{service}` | cAdvisor | Also counts reclaimable kernel slab, so it sits near the limit on long-running containers; not used for alerting |
| `container_spec_memory_limit_bytes{service}` | cAdvisor | 0 when the container has no limit. App containers have no swap (`memswap_limit` = memory limit), so hitting it means an OOM kill |
| `container_oom_events_total{service}` | cAdvisor | OOM kills in the container (counter survives in-place restarts) |
| `container_cpu_usage_seconds_total{service}` | cAdvisor | |
| `pg_stat_activity_count{application_name, state, backend_type, wait_event_type, ...}` | postgres_exporter | Connections; `application_name` is the service name |
| `pg_stat_activity_max_tx_duration{application_name, state, ...}` | postgres_exporter | Age of the oldest transaction per group |
| `pg_settings_max_connections` | postgres_exporter | |
| `pg_up` | postgres_exporter | |
| `redis_up`, `redis_memory_used_bytes`, `redis_connected_clients` | redis_exporter | |
| `redis_key_size{key="notifications"}` | redis_exporter | Queue depth measured outside the notifier (used by queue alerts) |
| `redis_key_size{key="notifications:processing"}` | redis_exporter | Jobs the notifier has taken but not finished (normally 0 or 1) |
| `node_filesystem_avail_bytes`, `node_filesystem_size_bytes` | node-exporter | Host disk |

## Recording rules

| Name | Labels | Meaning |
|---|---|---|
| `service:http_requests:rate1m` | service | Request rate (probes excluded) |
| `service:http_errors:rate1m` | service | 5xx rate (0 when there are none) |
| `service:http_error_ratio:rate1m` | service | 5xx / all |
| `service:http_latency_p95:1m`, `service:http_latency_p99:1m` | service | Latency quantiles |
| `service_route:http_requests:rate1m` | service, route, method | Per-route request rate |
| `service_route:http_latency_p95:1m` | service, route, method | Per-route p95 |
| `slo:http_latency_p95:seconds`, `slo:http_error_ratio:ratio` | service | SLO constants (mirror catalog/slos.yaml) |

## Logs (Loki)
One JSON object per line: `ts, level, service, version, logger, msg`, plus when present
`trace_id, route, method, status, duration_ms, data` and for errors
`error.type, error.message, error.stack`. Loki labels: `service`, `level` only (Loki also adds
`service_name`, a copy of `service`). `trace_id` and `route` are structured metadata:
`{service="orders"} | trace_id="<id>"`.
