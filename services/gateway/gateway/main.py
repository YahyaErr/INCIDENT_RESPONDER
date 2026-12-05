"""Edge gateway: forwards /api/{orders,stock,payments}/* to the owning service."""

import asyncio
from contextlib import asynccontextmanager

import httpx
from fastapi import Request, Response
from fastapi.responses import JSONResponse

from common import tracing
from common.app import create_app
from common.config import BaseServiceSettings
from common.http import make_client
from common.logging import get_logger


class Settings(BaseServiceSettings):
    orders_url: str = "http://orders:8000"
    inventory_url: str = "http://inventory:8000"
    payments_url: str = "http://payments:8000"
    http_read_timeout: float = 5.0


settings = Settings()
log = get_logger("gateway")

# gateway prefix -> (upstream name, upstream base url, upstream path prefix)
ROUTES = {
    "orders": ("orders", settings.orders_url, "/orders"),
    "stock": ("inventory", settings.inventory_url, "/stock"),
    "payments": ("payments", settings.payments_url, "/payments"),
}
# payments exposes /pay and /refund at its root, so these two skip the /payments prefix.
PAYMENTS_ROOT_PATHS = {"pay", "refund"}


@asynccontextmanager
async def lifespan(app):
    # One client per upstream so client metrics carry target=<upstream>.
    app.state.clients = {
        upstream: make_client(settings, upstream, url) for upstream, url, _ in ROUTES.values()
    }
    yield
    for client in app.state.clients.values():
        await client.aclose()


async def downstreams_healthy() -> None:
    results = await asyncio.gather(*(c.get("/health") for c in app.state.clients.values()))
    for r in results:
        r.raise_for_status()


app = create_app(settings, lifespan=lifespan, ready_checks={"downstreams": downstreams_healthy})


def _error(status: int, error: str, upstream: str, detail: str) -> JSONResponse:
    return JSONResponse(
        {"error": error, "upstream": upstream, "detail": detail}, status_code=status
    )


@app.api_route("/api/{service}", methods=["GET", "POST", "PUT", "DELETE"])
@app.api_route("/api/{service}/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy(service: str, request: Request, path: str = ""):
    route = ROUTES.get(service)
    if route is None:
        return _error(404, "unknown_route", service, f"no such API: /api/{service}")
    upstream, _, prefix = route
    # Low-cardinality route label for the catch-all proxy, e.g. /api/orders/*
    tracing.set_route_label(f"/api/{service}" + ("/*" if path else ""))
    if service == "payments" and path in PAYMENTS_ROOT_PATHS:
        target = f"/{path}"
    else:
        target = f"{prefix}/{path}" if path else prefix
    try:
        r = await app.state.clients[upstream].request(
            request.method,
            target,
            params=request.query_params,
            content=await request.body(),
            headers={"content-type": request.headers.get("content-type", "application/json")},
        )
    except httpx.TimeoutException as exc:
        log.error("%s %s -> %s timed out: %r", request.method, request.url.path, upstream, exc)
        return _error(504, "upstream_timeout", upstream, f"{upstream} did not respond in time")
    except httpx.HTTPError as exc:
        log.error("%s %s -> %s failed: %r", request.method, request.url.path, upstream, exc)
        return _error(502, "upstream_unreachable", upstream, f"{upstream} is unreachable")
    if r.status_code >= 500:
        log.error(
            "%s %s -> %s returned %s: %s",
            request.method,
            request.url.path,
            upstream,
            r.status_code,
            r.text[:200],
        )
        return _error(502, "upstream_error", upstream, f"{upstream} returned {r.status_code}")
    return Response(
        content=r.content, status_code=r.status_code, media_type=r.headers.get("content-type")
    )
