# mock-provider

Fake payment provider: `POST /charge`, `POST /refund`. Latency/error rate start from
`PROVIDER_LATENCY_MS` / `PROVIDER_ERROR_RATE` and can be changed at runtime only through the
internal control port: `GET/POST :9001/admin/config` (token-protected, see services/common).
