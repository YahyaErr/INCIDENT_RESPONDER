# External dependency degraded

> DRAFT - to be verified in drills

A third-party dependency (the payment provider, mock-provider here) is slow or returns errors.
We cannot fix it; we can limit the impact and escalate to the vendor.

## Signs
- `ProviderErrors` and/or `HighLatencyP95` for payments, then orders and gateway.
- Payments are stored as failed; orders return `payment_failed`.
- No deploy or config change on our side lines up with the start.

## Investigate
- Provider latency and results as seen by payments:
  `histogram_quantile(0.95, sum by (le) (rate(http_client_request_duration_seconds_bucket{service="payments", target="mock-provider"}[1m])))`
  and `sum by (status) (rate(http_client_requests_total{service="payments", target="mock-provider"}[1m]))`.
  `timeout` = slower than payments' read timeout; `502`/`5xx` = provider errors; `error` = no
  response at all (check bad-config.md: a wrong URL looks like this).
- Rule out our side: `make deploys s=payments since=6h` (config changes to the provider URL or
  timeouts).
- Impact: `service_route:http_latency_p95:1m{service="orders", route="/orders", method="POST"}`.

## Mitigate
- Fail fast so the slowness does not spread: lower payments' `HTTP_READ_TIMEOUT` (deployer
  `POST /config`); orders then answer quickly with `payment_failed` instead of waiting.
- Do not raise timeouts, restart or roll back our services.

## Escalate when
- Always, once confirmed: escalate to the provider (vendor contact in catalog/escalation.yaml)
  with error rate, latency and the start time. Revert any mitigation once the provider recovers.
