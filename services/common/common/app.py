"""App factory: /health, /ready, one middleware hook, and a logging exception handler."""

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from common.config import BaseServiceSettings
from common.logging import get_logger

ReadyCheck = Callable[[], Awaitable[Any]]

log = get_logger("common.app")


def _add_middleware(app: FastAPI) -> None:
    """The single place where middleware is registered. Phase 2 adds metrics here."""


def create_app(
    settings: BaseServiceSettings,
    lifespan: Any = None,
    ready_checks: dict[str, ReadyCheck] | None = None,
) -> FastAPI:
    app = FastAPI(title=settings.service_name, version=settings.service_version, lifespan=lifespan)
    checks = ready_checks or {}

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
