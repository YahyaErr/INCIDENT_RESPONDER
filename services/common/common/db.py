"""asyncpg pool plus the ONE helper through which all DB access goes.

Every query in every service uses `async with db.connection()` (or `db.transaction()`),
so connection acquire/release lives in exactly one place.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg

from common.config import BaseServiceSettings

_pool: asyncpg.Pool | None = None
_acquire_timeout: float = 5.0


async def init_pool(settings: BaseServiceSettings) -> None:
    global _pool, _acquire_timeout
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is not set")
    _acquire_timeout = settings.db_acquire_timeout
    _pool = await asyncpg.create_pool(
        dsn=settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
    )


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


@asynccontextmanager
async def connection() -> AsyncIterator[asyncpg.Connection]:
    """Acquire a connection (bounded by DB_ACQUIRE_TIMEOUT) and always release it."""
    if _pool is None:
        raise RuntimeError("DB pool is not initialised")
    conn = await _pool.acquire(timeout=_acquire_timeout)
    try:
        yield conn
    finally:
        await _pool.release(conn)


@asynccontextmanager
async def transaction() -> AsyncIterator[asyncpg.Connection]:
    async with connection() as conn, conn.transaction():
        yield conn


async def ping() -> None:
    async with connection() as conn:
        await conn.fetchval("select 1")
