"""Shared Prometheus metrics. Names and labels are documented in docs/metrics.md.

Every metric carries a `service` label. Served on a separate internal port (9000).
"""

import asyncio
import os

from prometheus_client import Counter, Gauge, Histogram, start_http_server

SERVICE = os.environ.get("SERVICE_NAME", "service")
VERSION = os.environ.get("SERVICE_VERSION", "dev")
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9000"))

# Bucket edges include every latency SLO threshold in catalog/slos.yaml (0.15, 0.25, 0.3)
# so histogram_quantile does not interpolate across a threshold.
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 1, 2.5, 5)
ACQUIRE_BUCKETS = (0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1, 2.5, 5)

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests served", ["service", "route", "method", "status"]
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration (server side)",
    ["service", "route", "method"],
    buckets=LATENCY_BUCKETS,
)
CLIENT_REQUESTS = Counter(
    "http_client_requests_total",
    "Outgoing HTTP calls; status is the HTTP code, or timeout/error",
    ["service", "target", "status"],
)
CLIENT_DURATION = Histogram(
    "http_client_request_duration_seconds",
    "Outgoing HTTP call duration",
    ["service", "target"],
    buckets=LATENCY_BUCKETS,
)

DB_POOL_MAX = Gauge("db_pool_max", "Configured max size of the DB pool", ["service"])
DB_POOL_IN_USE = Gauge("db_pool_in_use", "DB connections currently checked out", ["service"])
DB_POOL_IDLE = Gauge("db_pool_idle", "Open DB connections that are idle in the pool", ["service"])
DB_POOL_WAITING = Gauge(
    "db_pool_waiting", "Acquires currently waiting for a DB connection", ["service"]
)
DB_POOL_ACQUIRE = Histogram(
    "db_pool_acquire_duration_seconds",
    "Time to acquire a DB connection",
    ["service"],
    buckets=ACQUIRE_BUCKETS,
)
DB_POOL_ACQUIRE_TIMEOUTS = Counter(
    "db_pool_acquire_timeouts_total", "DB acquires that hit DB_ACQUIRE_TIMEOUT", ["service"]
)

EVENT_LOOP_LAG = Gauge(
    "event_loop_lag_seconds", "How late a 0.5s asyncio sleep woke up (last sample)", ["service"]
)
BUILD_INFO = Gauge("build_info", "Always 1; carries the running version", ["service", "version"])
APP_ERRORS = Counter(
    "app_errors_total", "Error-level log records, by exception type", ["service", "type"]
)

BUILD_INFO.labels(SERVICE, VERSION).set(1)

_server_started = False


def start_metrics_server() -> None:
    global _server_started
    if not _server_started:
        start_http_server(METRICS_PORT)
        _server_started = True


async def measure_event_loop_lag(interval: float = 0.5) -> None:
    loop = asyncio.get_running_loop()
    gauge = EVENT_LOOP_LAG.labels(SERVICE)
    while True:
        start = loop.time()
        await asyncio.sleep(interval)
        gauge.set(max(0.0, loop.time() - start - interval))
