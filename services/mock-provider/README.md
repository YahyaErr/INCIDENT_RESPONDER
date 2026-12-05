# mock-provider

Fake payment provider: `POST /charge`, `POST /refund`. Latency/error rate from `PROVIDER_LATENCY_MS` / `PROVIDER_ERROR_RATE`, changeable at runtime via `POST /admin/config`.
