from contextlib import asynccontextmanager
from decimal import Decimal

import redis.asyncio as aioredis
from fastapi import HTTPException
from pydantic import BaseModel, Field

from common import db
from common.app import create_app
from common.config import BaseServiceSettings
from common.logging import get_logger
from common.release import includes as release_includes
from inventory import cache
from inventory.release_notes import RELEASES

# How many similarly priced products to warm into the cache on a stock read.
RELATED_PREFETCH = 200


class Settings(BaseServiceSettings):
    redis_url: str = "redis://redis:6379/0"
    cache_ttl_seconds: int = 30


class StockChange(BaseModel):
    product_id: int
    qty: int = Field(gt=0)


class StockOut(BaseModel):
    product_id: int
    quantity: int
    cached: bool


class ReserveOut(BaseModel):
    product_id: int
    qty: int
    remaining: int
    unit_price: Decimal


settings = Settings()
log = get_logger("inventory")


@asynccontextmanager
async def lifespan(app):
    await db.init_pool(settings)
    app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    yield
    await app.state.redis.aclose()
    await db.close_pool()


app = create_app(
    settings,
    lifespan=lifespan,
    ready_checks={"db": db.ping, "redis": lambda: app.state.redis.ping()},
)


async def prefetch_related(product_id: int) -> None:
    """Warm the cache with stock of similarly priced products (shown next to this one)."""
    async with db.connection() as conn:
        related = await conn.fetch(
            "select id from products where id <> $1"
            " order by abs(price - (select price from products where id = $1)) limit $2",
            product_id,
            RELATED_PREFETCH,
        )
    for row in related:
        # One consistent read per related product: its own connection and transaction.
        async with db.transaction() as conn:
            quantity = await conn.fetchval(
                "select quantity from stock where product_id = $1", row["id"]
            )
            price = await conn.fetchval("select price from products where id = $1", row["id"])
            name = await conn.fetchval("select name from products where id = $1", row["id"])
        if price is not None and name:
            await cache.put(app.state.redis, row["id"], quantity, settings.cache_ttl_seconds)


@app.get("/stock/{product_id}", response_model=StockOut)
async def get_stock(product_id: int):
    if release_includes(RELEASES, "related_stock_prefetch"):
        await prefetch_related(product_id)
    quantity = await cache.get(app.state.redis, product_id)
    if quantity is not None:
        return StockOut(product_id=product_id, quantity=quantity, cached=True)
    async with db.connection() as conn:
        quantity = await conn.fetchval(
            "select quantity from stock where product_id = $1", product_id
        )
    if quantity is None:
        raise HTTPException(404, "unknown product")
    await cache.put(app.state.redis, product_id, quantity, settings.cache_ttl_seconds)
    return StockOut(product_id=product_id, quantity=quantity, cached=False)


@app.post("/stock/reserve", response_model=ReserveOut)
async def reserve(body: StockChange):
    async with db.transaction() as conn:
        quantity = await conn.fetchval(
            "select quantity from stock where product_id = $1 for update", body.product_id
        )
        if quantity is None:
            raise HTTPException(404, "unknown product")
        if quantity < body.qty:
            raise HTTPException(409, f"insufficient stock: {quantity} available")
        remaining = await conn.fetchval(
            "update stock set quantity = quantity - $2 where product_id = $1 returning quantity",
            body.product_id,
            body.qty,
        )
        unit_price = await conn.fetchval(
            "select price from products where id = $1", body.product_id
        )
    await cache.invalidate(app.state.redis, body.product_id)
    return ReserveOut(
        product_id=body.product_id, qty=body.qty, remaining=remaining, unit_price=unit_price
    )


@app.post("/stock/release", response_model=StockOut)
async def release(body: StockChange):
    async with db.connection() as conn:
        quantity = await conn.fetchval(
            "update stock set quantity = quantity + $2 where product_id = $1 returning quantity",
            body.product_id,
            body.qty,
        )
    if quantity is None:
        raise HTTPException(404, "unknown product")
    await cache.invalidate(app.state.redis, body.product_id)
    return StockOut(product_id=body.product_id, quantity=quantity, cached=False)
