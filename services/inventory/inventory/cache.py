"""Redis cache for stock levels. Phase 3's "leak memory" flag goes in this file."""

from redis.asyncio import Redis

from common.logging import get_logger

log = get_logger("inventory.cache")


def _key(product_id: int) -> str:
    return f"stock:{product_id}"


async def get(redis: Redis, product_id: int) -> int | None:
    try:
        value = await redis.get(_key(product_id))
    except Exception as exc:
        log.error("cache get product=%s failed, falling back to DB: %r", product_id, exc)
        return None
    return int(value) if value is not None else None


async def put(redis: Redis, product_id: int, quantity: int, ttl_seconds: int) -> None:
    try:
        await redis.set(_key(product_id), quantity, ex=ttl_seconds)
    except Exception as exc:
        log.error("cache set product=%s failed: %r", product_id, exc)


async def invalidate(redis: Redis, product_id: int) -> None:
    try:
        await redis.delete(_key(product_id))
    except Exception as exc:
        log.error("cache invalidate product=%s failed: %r", product_id, exc)
