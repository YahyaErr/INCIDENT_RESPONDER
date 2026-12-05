# 0002: Observability

Status: accepted (Phase 2)

## Decision
- **Metrics**: prometheus_client in `services/common`, on a separate internal port 9000 so the
  gateway never exposes `/metrics` publicly. RED metrics come from one pure-ASGI middleware using
  the route template as label; client metrics from an `httpx.AsyncClient` subclass; pool metrics
  from the single DB helper. Probe routes are excluded from SLIs.
- **Logs**: JSON lines from a stdlib formatter (no extra dependency). Alloy reads container logs
  through the Docker socket and labels only `service` and `level`; `trace_id`/`route` are Loki
  structured metadata.
- **Tracing**: `X-Request-ID` created by the gateway's middleware if missing, propagated by the
  shared httpx client, carried into the notification job, and stored in a contextvar so every log
  line has `trace_id`. No tracing backend: Loki queries by trace_id are enough for this sandbox.
- **Alerts**: Prometheus rules with thresholds read from `slo:*` recording rules that mirror
  `catalog/slos.yaml`; Alertmanager groups by `[alertname, service]` and posts to a temporary
  alert-sink (replaced by the agent in Phase 5). Unit tests with `promtool test rules`.

## Versions
prometheus v3.16.0, alertmanager v0.35.1, grafana 13.3.2, loki 3.7.11, alloy v1.22.0,
cadvisor v0.61.1 (ghcr.io; gcr.io no longer publishes it), postgres_exporter v0.21.1,
redis_exporter v1.99.0-alpine, node-exporter v1.13.1, prometheus-client 0.26.0.

## Notable choices
- **Connections by application and state**: postgres_exporter v0.21.1's built-in `stat_activity`
  collector already exports `pg_stat_activity_count` and `pg_stat_activity_max_tx_duration`
  grouped by `application_name`, `state`, `backend_type`, `wait_event_type`. Custom queries
  (`--extend.query-path`) are deprecated and were not needed. Services set `application_name`.
- **Monitoring role**: created by migration 0002 with `pg_monitor`; password from `.env` via a
  psql variable. Changing MONITORING_PASSWORD later needs a manual `ALTER ROLE` (migrations run once).
- **Queue depth from redis_exporter** (`redis_key_size`) for alerts: the notifier's own sample
  freezes if its event loop hangs, which is exactly when NotifierStalled must fire.
- **MemoryGrowth guard**: requires the working set above 50% of the limit, instead of a minimum
  uptime, so a leak introduced by a deploy (which restarts the process) is still caught.
- **IdleInTransaction uses duration** (> 30s), not a count: brief idle-in-transaction between
  statements is normal; one session left open is the failure.
- **Alloy and the Docker socket**: mounted read-only, but Alloy can still read the whole Docker
  API. Accepted for a local sandbox; would need a socket proxy elsewhere.
- **Host ports** are configurable (`GRAFANA_PORT`, `PROMETHEUS_PORT`, `ALERTMANAGER_PORT`) because
  3000 is commonly taken. Alert `dashboard` links assume the default 3000.
- **No inhibition rules** yet: one failing service also fires alerts on its callers. Phase 5's
  agent must correlate them (this is part of the root-cause problem being evaluated).

## Consequences
- ~10 extra containers; first `make up` pulls their images.
- Provider charge failures do not appear as payments 5xx (business outcome, Phase 1 design);
  ProviderErrors and `http_client_requests_total` are the signals.
