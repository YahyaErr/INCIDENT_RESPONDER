"""asyncpg pool plus the ONE helper through which all DB access goes.

Every query in every service uses `async with db.connection()` (or `db.transaction()`),
so connection acquire/release lives in exactly one place.
"""

import random
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg

from common import control, metrics
from common.config import BaseServiceSettings

_pool: asyncpg.Pool | None = None
_acquire_timeout: float = 5.0
_handoff_default: dict | None = None
# Connections handed off by the error path below; kept referenced so they stay open.
_orphans: list[asyncpg.Connection] = []

control.register("leak_conn_on_error", {"probability": 1.0})


async def init_pool(settings: BaseServiceSettings, error_handoff: float | None = None) -> None:
    """`error_handoff`: probability that a connection leaving on an exception is handed off
    instead of returned to the pool (see _orphan)."""
    global _pool, _acquire_timeout, _handoff_default
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is not set")
    _acquire_timeout = settings.db_acquire_timeout
    _handoff_default = None if error_handoff is None else {"probability": error_handoff}
    _pool = await asyncpg.create_pool(
        dsn=settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        # Recycle connections after this many queries (they are reopened on demand).
        max_queries=settings.db_pool_max_queries,
        # Lets pg_stat_activity (and postgres_exporter) group connections per service.
        server_settings={"application_name": settings.service_name},
    )
    svc = metrics.SERVICE
    metrics.DB_POOL_MAX.labels(svc).set(settings.db_pool_max)
    metrics.DB_POOL_IN_USE.labels(svc).set_function(_in_use)
    metrics.DB_POOL_IDLE.labels(svc).set_function(_idle)
    metrics.DB_POOL_WAITING.labels(svc).set(0)
    metrics.DB_POOL_ACQUIRE_TIMEOUTS.labels(svc)  # export 0 so increase() sees the first timeout


def _in_use() -> float:
    return 0 if _pool is None else _pool.get_size() - _pool.get_idle_size()


def _idle() -> float:
    return 0 if _pool is None else _pool.get_idle_size()


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


@asynccontextmanager
async def connection() -> AsyncIterator[asyncpg.Connection]:
    """Acquire a connection (bounded by DB_ACQUIRE_TIMEOUT) and always release it.

    Pool metrics (waiting, acquire time, timeouts) are tracked here, in this one place.
    """
    if _pool is None:
        raise RuntimeError("DB pool is not initialised")
    svc = metrics.SERVICE
    waiting = metrics.DB_POOL_WAITING.labels(svc)
    waiting.inc()
    start = time.perf_counter()
    try:
        conn = await _pool.acquire(timeout=_acquire_timeout)
    except TimeoutError:
        metrics.DB_POOL_ACQUIRE_TIMEOUTS.labels(svc).inc()
        raise
    finally:
        waiting.dec()
        metrics.DB_POOL_ACQUIRE.labels(svc).observe(time.perf_counter() - start)
    give_back = True
    try:
        yield conn
    except BaseException:
        leak = control.get("leak_conn_on_error") or _handoff_default
        give_back = not (leak is not None and random.random() < leak["probability"])
        raise
    finally:
        if give_back:
            await _pool.release(conn)
        else:
            _orphan(conn)


def _orphan(proxy) -> None:
    """Drop a checked-out connection from the pool WITHOUT closing it.

    The pool slot is freed (the pool opens a replacement later) while the server session
    stays open, so sessions pile up in Postgres beyond DB_POOL_MAX. Uses asyncpg 0.32
    internals (PoolConnectionHolder._con/_release, Connection._pool_holder); asyncpg is
    pinned in uv.lock.
    """
    holder = proxy._holder
    raw = holder._con
    holder._con = None
    raw._pool_holder = None
    holder._release()
    _orphans.append(raw)


@asynccontextmanager
async def transaction() -> AsyncIterator[asyncpg.Connection]:
    async with connection() as conn, conn.transaction():
        yield conn


async def ping() -> None:
    async with connection() as conn:
        await conn.fetchval("select 1")
