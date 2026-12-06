"""Pure ASGI middleware: trace id, RED metrics by route template, one access-log line."""

import hashlib
import time
from typing import Any

from common import control, metrics, tracing
from common.logging import get_logger

log = get_logger("access")
_HEADER = tracing.TRACE_HEADER.lower().encode()
# Probes are measured but not access-logged (Docker calls /ready every 5s).
_QUIET_ROUTES = {"/health", "/ready"}

control.register("block_event_loop", {"ms_per_request": 200})


def _digest_payload(budget_ms: float) -> None:
    """Synchronous CPU work on the event loop thread."""
    deadline = time.perf_counter() + budget_ms / 1000
    block = b"\x00" * 4096
    while time.perf_counter() < deadline:
        block = hashlib.sha256(block).digest() * 128


class ObservabilityMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = dict(scope.get("headers") or []).get(_HEADER, b"").decode()
        trace_id = incoming or tracing.new_trace_id()
        trace_token = tracing.trace_id_var.set(trace_id)
        ctx_token = tracing.request_ctx_var.set({"method": scope["method"], "scope": scope})
        status = 500
        start = time.perf_counter()

        async def send_wrapper(message: dict) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message.setdefault("headers", [])
                message["headers"] = [*message["headers"], (_HEADER, trace_id.encode())]
            await send(message)

        try:
            busy = control.get("block_event_loop")
            if busy is not None and scope["path"] not in _QUIET_ROUTES:
                _digest_payload(busy["ms_per_request"])
            await self.app(scope, receive, send_wrapper)
        finally:
            duration = time.perf_counter() - start
            route = tracing.route_template(scope) or "unmatched"
            method = scope["method"]
            metrics.HTTP_REQUESTS.labels(metrics.SERVICE, route, method, str(status)).inc()
            metrics.HTTP_DURATION.labels(metrics.SERVICE, route, method).observe(duration)
            if route not in _QUIET_ROUTES:
                log.info(
                    "%s %s %s",
                    method,
                    route,
                    status,
                    extra={"status": status, "duration_ms": round(duration * 1000, 2)},
                )
            tracing.request_ctx_var.reset(ctx_token)
            tracing.trace_id_var.reset(trace_token)
