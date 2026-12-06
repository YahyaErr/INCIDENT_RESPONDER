"""App factory: /health, /ready, one middleware hook, metrics server, logging exception handler."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from common import control, metrics
from common.config import BaseServiceSettings
from common.logging import get_logger
from common.middleware import ObservabilityMiddleware

ReadyCheck = Callable[[], Awaitable[Any]]

log = get_logger("common.app")


def _add_middleware(app: FastAPI) -> None:
    """The single place where middleware is registered."""
    app.add_middleware(ObservabilityMiddleware)


def create_app(
    settings: BaseServiceSettings,
    lifespan: Any = None,
    ready_checks: dict[str, ReadyCheck] | None = None,
) -> FastAPI:
    checks = ready_checks or {}

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        # Metrics on a separate internal port; event-loop lag sampled in the background.
        metrics.start_metrics_server()
        control.start(asyncio.get_running_loop())
        lag_task = asyncio.create_task(metrics.measure_event_loop_lag())
        try:
            if lifespan is None:
                yield
            else:
                async with lifespan(app):
                    yield
        finally:
            lag_task.cancel()

    app = FastAPI(title=settings.service_name, version=settings.service_version, lifespan=_lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {
            "status": "ok",
            "service": settings.service_name,
            "version": settings.service_version,
        }

    @app.get("/ready")
    async def ready() -> JSONResponse:
        failed: dict[str, str] = {}
        for name, check in checks.items():
            try:
                await check()
            except Exception as exc:
                log.error("GET /ready: check %s failed: %r", name, exc)
                failed[name] = repr(exc)
        if failed:
            return JSONResponse({"status": "not_ready", "failed": failed}, status_code=503)
        return JSONResponse({"status": "ready"})

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.error("%s %s failed: %r", request.method, request.url.path, exc, exc_info=exc)
        return JSONResponse({"error": "internal_error"}, status_code=500)

    _add_middleware(app)
    return app
