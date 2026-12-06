"""Redis cache for stock levels, plus an in-process record of recent key activity."""

import time

from prometheus_client import Counter
from redis.asyncio import Redis

from common import control, release
from common.logging import get_logger
from common.metrics import SERVICE
from inventory.release_notes import RELEASES

log = get_logger("inventory.cache")

CACHE_REQUESTS = Counter(
    "cache_requests_total", "Stock cache lookups by result", ["service", "result"]
)
for _result in ("hit", "miss", "error"):
    CACHE_REQUESTS.labels(SERVICE, _result)


RECENT_KEYS_DEFAULT = {"bytes_per_request": 20000}
control.register("leak_memory", dict(RECENT_KEYS_DEFAULT))
_ALWAYS_ON = release.includes(RELEASES, "recent_keys_always_on")

# Recent key activity (key, op, time, snapshot). Nothing ever trims it while the setting
# below is active.
_recent: list[tuple[str, str, float, bytes]] = []


def _key(product_id: int) -> str:
    return f"stock:{product_id}"


def _track(key: str, op: str) -> None:
    keep = control.get("leak_memory")
    if keep is None and _ALWAYS_ON:
        keep = RECENT_KEYS_DEFAULT
    if keep is not None:
        # b"." * n writes every byte, so the memory is resident (counts in RSS).
        _recent.append((key, op, time.time(), b"." * keep["bytes_per_request"]))


async def get(redis: Redis, product_id: int) -> int | None:
    _track(_key(product_id), "get")
    try:
        value = await redis.get(_key(product_id))
    except Exception as exc:
        CACHE_REQUESTS.labels(SERVICE, "error").inc()
        log.error("cache get product=%s failed, falling back to DB: %r", product_id, exc)
        return None
    CACHE_REQUESTS.labels(SERVICE, "miss" if value is None else "hit").inc()
    return int(value) if value is not None else None


async def put(redis: Redis, product_id: int, quantity: int, ttl_seconds: int) -> None:
    try:
        await redis.set(_key(product_id), quantity, ex=ttl_seconds)
    except Exception as exc:
        log.error("cache set product=%s failed: %r", product_id, exc)


async def invalidate(redis: Redis, product_id: int) -> None:
    _track(_key(product_id), "invalidate")
    try:
        await redis.delete(_key(product_id))
    except Exception as exc:
        log.error("cache invalidate product=%s failed: %r", product_id, exc)
