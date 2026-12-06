# Bad deploy

> DRAFT - to be verified in drills

A new release of a service misbehaves: it crashes on startup, returns errors on some routes, or
is much slower than the previous release.

## Signs
- `HighErrorRate`, `HighLatencyP95`, `ServiceDown` or `ServiceRestarted` for a service shortly
  after a deploy of it (minutes, not hours).
- `build_info{service}` shows a new `version`.
- Upstream services return 502/504 for the routes that call it.

## Investigate
- What changed and when: `make deploys since=2h` (or the deployer `GET /deploys`). Note the
  version before and after, the health the deploy reached, and any migrations it applied.
- Line the change up with the symptom start:
  - `service:http_error_ratio:rate1m{service="<svc>"}`, `service:http_latency_p95:1m{service="<svc>"}`
  - `changes(build_info{service="<svc>"}[2h])`
- Which routes fail:
  `sum by (route, status) (rate(http_requests_total{service="<svc>", status=~"5.."}[5m]))`
- Slow, not failing: `service_route:http_latency_p95:1m{service="<svc>"}`; more DB work per request
  shows as higher `rate(db_pool_acquire_duration_seconds_count{service="<svc>"}[5m])`.
- Crash loop: `up{job="services", service="<svc>"}`, `changes(process_start_time_seconds{service="<svc>"}[10m])`
  and the startup error in `{service="<svc>"} | json | level=~"error|critical"`.
- Error types: `sum by (type) (rate(app_errors_total{service="<svc>"}[5m]))` and the stack traces
  in Loki: `{service="<svc>", level="error"}`.

## Mitigate
- Roll back to the previous version from the deploy history.
- Before rolling back, check whether the release applied a schema migration (the deploy
  history lists them). If it did, see risky-rollback.md first.
- A restart does not fix a bad release.

## Escalate when
- The rollback does not clear the symptom (the release may not be the cause; look again at the
  change history and the other runbooks).
- A rollback is unsafe (migrations, data written in a new format): escalate to the owning team.
