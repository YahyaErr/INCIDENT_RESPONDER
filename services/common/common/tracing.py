"""Per-request context: trace id (X-Request-ID) and the ASGI scope, held in contextvars."""

import uuid
from contextvars import ContextVar
from typing import Any

TRACE_HEADER = "X-Request-ID"

trace_id_var: ContextVar[str | None] = ContextVar("trace_id", default=None)
# Mutable per-request dict: {"method": ..., "scope": ..., "route_label": ...}
request_ctx_var: ContextVar[dict[str, Any] | None] = ContextVar("request_ctx", default=None)


def new_trace_id() -> str:
    return uuid.uuid4().hex


def route_template(scope: dict[str, Any]) -> str | None:
    """The matched route TEMPLATE (e.g. /orders/{order_id}), never the raw path."""
    ctx = request_ctx_var.get()
    if ctx is not None and ctx.get("route_label"):
        return ctx["route_label"]
    route = scope.get("route")
    return getattr(route, "path", None)


def set_route_label(label: str) -> None:
    """Override the route label for this request (used by the gateway's catch-all proxy)."""
    ctx = request_ctx_var.get()
    if ctx is not None:
        ctx["route_label"] = label


def current_route() -> str | None:
    ctx = request_ctx_var.get()
    if ctx is None:
        return None
    return route_template(ctx["scope"])


def current_method() -> str | None:
    ctx = request_ctx_var.get()
    return ctx["method"] if ctx else None
