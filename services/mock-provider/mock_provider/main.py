"""Mock payment provider. Latency and error rate are its own behaviour, tunable at runtime."""

import asyncio
import random
import uuid
from decimal import Decimal

from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from common.app import create_app
from common.config import BaseServiceSettings
from common.logging import get_logger


class Settings(BaseServiceSettings):
    provider_latency_ms: int = 50
    provider_error_rate: float = 0.0


class ChargeIn(BaseModel):
    order_id: int
    amount: Decimal


class RefundIn(BaseModel):
    provider_ref: str


class ConfigIn(BaseModel):
    latency_ms: int | None = Field(default=None, ge=0)
    error_rate: float | None = Field(default=None, ge=0, le=1)


settings = Settings()
log = get_logger("mock_provider")
runtime = {"latency_ms": settings.provider_latency_ms, "error_rate": settings.provider_error_rate}
app = create_app(settings)


async def _simulate() -> JSONResponse | None:
    await asyncio.sleep(runtime["latency_ms"] / 1000)
    if random.random() < runtime["error_rate"]:
        return JSONResponse({"error": "provider_error"}, status_code=502)
    return None


@app.post("/charge")
async def charge(body: ChargeIn):
    if (failure := await _simulate()) is not None:
        log.warning("POST /charge order=%s: simulated provider error", body.order_id)
        return failure
    return {"provider_ref": f"ch_{uuid.uuid4().hex[:16]}"}


@app.post("/refund")
async def refund(body: RefundIn):
    if (failure := await _simulate()) is not None:
        log.warning("POST /refund ref=%s: simulated provider error", body.provider_ref)
        return failure
    return {"provider_ref": body.provider_ref, "status": "refunded"}


@app.get("/admin/config")
async def get_config():
    return runtime


@app.post("/admin/config")
async def set_config(body: ConfigIn):
    if body.latency_ms is not None:
        runtime["latency_ms"] = body.latency_ms
    if body.error_rate is not None:
        runtime["error_rate"] = body.error_rate
    log.info("provider config changed: %s", runtime)
    return runtime
