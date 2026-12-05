# gateway

Only service exposed to the host (127.0.0.1:8080). Forwards `/api/orders*`, `/api/stock/*`, `/api/payments/*` (and `POST /api/payments/refund`) with timeouts; returns 502/504 JSON errors when a downstream fails.
