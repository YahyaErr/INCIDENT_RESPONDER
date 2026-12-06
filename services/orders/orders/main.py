import json
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal

import httpx
import redis.asyncio as aioredis
from fastapi import HTTPException
from pydantic import BaseModel, Field

from common import db, release, tracing
from common.app import create_app
from common.config import BaseServiceSettings
from common.http import make_client
from common.logging import get_logger

# Release notes: which changes each release of this service shipped.
RELEASES: dict[str, set[str]] = {
    "1.0.1": {"finalize_connection_reuse"},
    "1.1.0": {"customer_ref"},
}
CUSTOMER_COLUMN = "customer_ref" if release.includes(RELEASES, "customer_ref") else "customer_id"


class Settings(BaseServiceSettings):
    inventory_url: str = "http://inventory:8000"
    payments_url: str = "http://payments:8000"
    redis_url: str = "redis://redis:6379/0"


class OrderIn(BaseModel):
    customer_id: int
    product_id: int
    qty: int = Field(gt=0)


class OrderOut(BaseModel):
    id: int
    customer_id: int
    product_id: int
    qty: int
    amount: Decimal
    status: str
    created_at: datetime
    payment_id: int | None = None


class PaymentFailed(Exception):
    """The charge did not succeed; the order is recorded as payment_failed."""


settings = Settings()
log = get_logger("orders")


@asynccontextmanager
async def lifespan(app):
    await db.init_pool(
        settings,
        error_handoff=1.0 if release.includes(RELEASES, "finalize_connection_reuse") else None,
    )
    app.state.inventory = make_client(settings, "inventory", settings.inventory_url)
    app.state.payments = make_client(settings, "payments", settings.payments_url)
    app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    yield
    await app.state.inventory.aclose()
    await app.state.payments.aclose()
    await app.state.redis.aclose()
    await db.close_pool()


app = create_app(
    settings,
    lifespan=lifespan,
    ready_checks={"db": db.ping, "redis": lambda: app.state.redis.ping()},
)


async def finalize(order_id: int, paid: bool) -> None:
    """Record the final status. Raises PaymentFailed after recording a failed payment."""
    async with db.connection() as conn:
        await conn.execute(
            "update orders set status = $1 where id = $2",
            "paid" if paid else "payment_failed",
            order_id,
        )
        if not paid:
            raise PaymentFailed(order_id)


async def release_stock(order_id: int | None, product_id: int, qty: int) -> None:
    try:
        r = await app.state.inventory.post(
            "/stock/release", json={"product_id": product_id, "qty": qty}
        )
        r.raise_for_status()
    except httpx.HTTPError as exc:
        log.error(
            "order=%s: stock release failed (product=%s qty=%s): %r", order_id, product_id, qty, exc
        )


@app.post("/orders", status_code=201, response_model=OrderOut)
async def create_order(body: OrderIn):
    # 1) reserve stock
    try:
        r = await app.state.inventory.post(
            "/stock/reserve", json={"product_id": body.product_id, "qty": body.qty}
        )
    except httpx.HTTPError as exc:
        log.error("POST /orders: inventory reserve failed: %r", exc)
        raise HTTPException(502, "inventory unavailable") from exc
    if r.status_code == 409:
        raise HTTPException(409, "insufficient stock")
    if r.status_code != 200:
        log.error("POST /orders: inventory reserve returned %s: %s", r.status_code, r.text)
        raise HTTPException(502, "inventory error")
    amount = Decimal(r.json()["unit_price"]) * body.qty

    # 2) insert the order as pending (no DB connection is held across the HTTP calls)
    try:
        async with db.connection() as conn:
            order = await conn.fetchrow(
                f"insert into orders ({CUSTOMER_COLUMN}, product_id, qty, amount, status)"
                " values ($1, $2, $3, $4, 'pending') returning *",
                body.customer_id,
                body.product_id,
                body.qty,
                amount,
            )
    except Exception:
        log.exception("POST /orders: insert failed, releasing stock")
        await release_stock(None, body.product_id, body.qty)
        raise

    # 3) charge
    payment_id, paid = None, False
    try:
        pr = await app.state.payments.post(
            "/pay", json={"order_id": order["id"], "amount": str(amount)}
        )
        if pr.status_code == 201:
            payment = pr.json()
            payment_id, paid = payment["id"], payment["status"] == "paid"
        else:
            log.error("order=%s: payments returned %s: %s", order["id"], pr.status_code, pr.text)
    except httpx.HTTPError as exc:
        log.error("order=%s: payments call failed: %r", order["id"], exc)

    # 4) final status; give stock back on failure
    status = "paid" if paid else "payment_failed"
    try:
        await finalize(order["id"], paid)
    except PaymentFailed:
        await release_stock(order["id"], body.product_id, body.qty)

    # 5) notification job
    try:
        await app.state.redis.rpush(
            "notifications",
            json.dumps(
                {"order_id": order["id"], "status": status, "trace_id": tracing.trace_id_var.get()}
            ),
        )
    except Exception:
        log.exception("POST /orders: order=%s notification push failed", order["id"])

    out = {**dict(order), "status": status, "payment_id": payment_id}
    out["customer_id"] = out.pop(CUSTOMER_COLUMN)
    return out


@app.get("/orders/{order_id}", response_model=OrderOut)
async def get_order(order_id: int):
    async with db.connection() as conn:
        row = await conn.fetchrow("select * from orders where id = $1", order_id)
    if row is None:
        raise HTTPException(404, "order not found")
    return dict(row)
