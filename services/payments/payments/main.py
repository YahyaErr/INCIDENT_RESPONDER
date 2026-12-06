from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel

from common import db, features, release
from common.app import create_app
from common.config import BaseServiceSettings
from common.http import make_client
from common.logging import get_logger

# Release notes: which changes each release of this service shipped.
RELEASES: dict[str, set[str]] = {
    "1.0.1": {"partial_refunds"},
    "1.0.2": {"provider_base_url"},
    "1.1.0": {"gift_cards"},
}

if release.includes(RELEASES, "provider_base_url"):

    class Settings(BaseServiceSettings):
        provider_base_url: str

        @property
        def provider_url(self) -> str:
            return self.provider_base_url

else:

    class Settings(BaseServiceSettings):
        provider_url: str = "http://mock-provider:8000"


class PayIn(BaseModel):
    order_id: int
    amount: Decimal


class RefundIn(BaseModel):
    payment_id: int


class GiftCardIn(BaseModel):
    amount: Decimal
    customer_id: int


class PaymentOut(BaseModel):
    id: int
    order_id: int
    amount: Decimal
    status: str
    provider_ref: str | None
    created_at: datetime


settings = Settings()
log = get_logger("payments")


@asynccontextmanager
async def lifespan(app):
    await db.init_pool(settings)
    app.state.provider = make_client(settings, "mock-provider", settings.provider_url)
    yield
    await app.state.provider.aclose()
    await db.close_pool()


app = create_app(settings, lifespan=lifespan, ready_checks={"db": db.ping})


@app.post("/pay", status_code=201, response_model=PaymentOut)
async def pay(body: PayIn):
    """Always returns the stored payment; a provider failure is stored as status 'failed'."""
    provider_ref, status = None, "failed"
    try:
        r = await app.state.provider.post(
            "/charge", json={"order_id": body.order_id, "amount": str(body.amount)}
        )
        if r.status_code == 200:
            provider_ref, status = r.json()["provider_ref"], "paid"
        else:
            log.warning("POST /pay order=%s: provider returned %s", body.order_id, r.status_code)
    except httpx.HTTPError as exc:
        log.warning("POST /pay order=%s: provider call failed: %r", body.order_id, exc)
    async with db.connection() as conn:
        row = await conn.fetchrow(
            "insert into payments (order_id, amount, status, provider_ref)"
            " values ($1, $2, $3, $4) returning *",
            body.order_id,
            body.amount,
            status,
            provider_ref,
        )
    return dict(row)


@app.post("/refund", response_model=PaymentOut)
async def refund(body: RefundIn):
    async with db.connection() as conn:
        row = await conn.fetchrow("select * from payments where id = $1", body.payment_id)
    if row is None:
        raise HTTPException(404, "payment not found")
    if row["status"] != "paid":
        raise HTTPException(409, f"payment is {row['status']}, only paid payments can be refunded")
    if release.includes(RELEASES, "partial_refunds"):
        remaining = row["amount"] - row["refunded_amount"]
        if remaining <= 0:
            raise HTTPException(409, "payment is already fully refunded")
    try:
        r = await app.state.provider.post("/refund", json={"provider_ref": row["provider_ref"]})
    except httpx.HTTPError as exc:
        log.error("POST /refund payment=%s: provider call failed: %r", body.payment_id, exc)
        raise HTTPException(502, "provider unavailable") from exc
    if r.status_code != 200:
        log.error("POST /refund payment=%s: provider returned %s", body.payment_id, r.status_code)
        raise HTTPException(502, "provider error")
    async with db.connection() as conn:
        updated = await conn.fetchrow(
            "update payments set status = 'refunded' where id = $1 and status = 'paid' returning *",
            body.payment_id,
        )
    if updated is None:
        raise HTTPException(409, "payment was refunded concurrently")
    return dict(updated)


# Gift cards get a 5% bonus on their face value.
GIFT_CARD_BONUS = 1.05

if release.includes(RELEASES, "gift_cards"):

    @app.post("/gift-cards", status_code=201)
    async def buy_gift_card(body: GiftCardIn):
        if not await features.enabled("gift_cards_enabled"):
            raise HTTPException(404, "Not Found")
        face_value = body.amount * GIFT_CARD_BONUS
        r = await app.state.provider.post(
            "/charge", json={"order_id": 0, "amount": str(body.amount)}
        )
        if r.status_code != 200:
            raise HTTPException(502, "provider error")
        return {
            "customer_id": body.customer_id,
            "paid": str(body.amount),
            "face_value": str(face_value),
            "provider_ref": r.json()["provider_ref"],
        }


@app.get("/payments/{payment_id}", response_model=PaymentOut)
async def get_payment(payment_id: int):
    async with db.connection() as conn:
        row = await conn.fetchrow("select * from payments where id = $1", payment_id)
    if row is None:
        raise HTTPException(404, "payment not found")
    return dict(row)
