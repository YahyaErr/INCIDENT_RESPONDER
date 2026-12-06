# Memory leak

> DRAFT - to be verified in drills

A process keeps memory it no longer needs; resident memory (RSS) grows with traffic until the
container hits its memory limit and is OOM-killed (no swap).

## Signs
- `MemoryGrowth` for one service; later `ServiceRestarted`, and `ServiceDown` if it crash-loops.
- RSS on the service dashboard grows in a straight line instead of levelling off after warm-up.
- OOM kills: container exit code 137, `container_oom_events_total` increases.
- Latency and errors usually stay normal until the kill, then a burst of 5xx/502 upstream.

## Investigate
- Growth rate and time left:
  - `deriv(container_memory_rss{service="<svc>"}[10m])` (bytes/s)
  - `container_memory_rss{service="<svc>"} / container_spec_memory_limit_bytes{service="<svc>"}`
- Does it follow traffic? Compare with `service:http_requests:rate1m{service="<svc>"}`; a leak per
  request grows faster under load and stops at idle.
- When did it start? Find the first point where the slope changed and compare with the change
  history: `make deploys s=<svc> since=6h` (deploys, config changes, feature flags) and
  `changes(build_info{service="<svc>"}[6h])`.
- OOM kills so far: `increase(container_oom_events_total{service="<svc>"}[1h])`.
- Logs around restarts: `{service="<svc>"} | json | level=~"error|critical"`.

## Mitigate
- The growth started with a release or config change: roll back that change. This fixes it.
- No change lines up with the start: restart the service to reset memory. This only buys time
  (roughly limit / growth rate). Watch the slope after the restart: if it grows again at the same
  rate, the defect is in the running code.
- Do not raise the memory limit as a fix; it only delays the next kill.

## Escalate when
- Memory grows again after a restart and no change can be rolled back: escalate to the owning
  team (catalog/escalation.yaml) with the growth rate, time to OOM and when it started.
- OOM kills repeat faster than restarts can absorb.
