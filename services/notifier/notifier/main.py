import asyncio
import json
import time
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from prometheus_client import Counter, Gauge, Histogram

from common import db, tracing
from common.app import create_app
from common.config import BaseServiceSettings
from common.logging import get_logger
from common.metrics import LATENCY_BUCKETS, SERVICE

QUEUE = "notifications"


class Settings(BaseServiceSettings):
    redis_url: str = "redis://redis:6379/0"


settings = Settings()
log = get_logger("notifier")

QUEUE_DEPTH = Gauge("queue_depth", "LLEN of the notifications list (sampled every 5s)", ["service"])
JOBS_PROCESSED = Counter("jobs_processed_total", "Notification jobs handled", ["service", "status"])
JOB_DURATION = Histogram(
    "job_duration_seconds", "Time to handle one job", ["service"], buckets=LATENCY_BUCKETS
)
LAST_JOB = Gauge(
    "last_job_processed_timestamp_seconds", "Unix time of the last successful job", ["service"]
)
for _status in ("ok", "error"):
    JOBS_PROCESSED.labels(SERVICE, _status)
# Start at process start, not 0, so a fresh notifier is not "stalled".
LAST_JOB.labels(SERVICE).set(time.time())


async def handle(raw: str) -> None:
    payload = json.loads(raw)
    token = tracing.trace_id_var.set(payload.get("trace_id"))
    try:
        await asyncio.sleep(0.05)  # simulate sending an email
        async with db.connection() as conn:
            await conn.execute(
                "insert into notifications (order_id, status) values ($1, 'sent')",
                payload["order_id"],
            )
        log.info("notification sent for order %s", payload["order_id"])
    finally:
        tracing.trace_id_var.reset(token)


async def worker(redis: aioredis.Redis) -> None:
    while True:
        raw = None
        try:
            item = await redis.blpop([QUEUE], timeout=1)
            if item is None:
                continue
            _, raw = item
            start = time.perf_counter()
            await handle(raw)
            JOB_DURATION.labels(SERVICE).observe(time.perf_counter() - start)
            JOBS_PROCESSED.labels(SERVICE, "ok").inc()
            LAST_JOB.labels(SERVICE).set(time.time())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            JOBS_PROCESSED.labels(SERVICE, "error").inc()
            log.error("worker: processing failed (job=%s): %r", raw, exc, exc_info=exc)
            await asyncio.sleep(1)


async def sample_queue_depth(redis: aioredis.Redis) -> None:
    while True:
        try:
            QUEUE_DEPTH.labels(SERVICE).set(await redis.llen(QUEUE))
        except Exception as exc:
            log.error("queue depth sample failed: %r", exc)
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app):
    await db.init_pool(settings)
    app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    app.state.worker = asyncio.create_task(worker(app.state.redis))
    sampler = asyncio.create_task(sample_queue_depth(app.state.redis))
    yield
    for task in (app.state.worker, sampler):
        task.cancel()
    await asyncio.gather(app.state.worker, sampler, return_exceptions=True)
    await app.state.redis.aclose()
    await db.close_pool()


async def worker_alive() -> None:
    if app.state.worker.done():
        raise RuntimeError("notification worker task has stopped")


app = create_app(
    settings,
    lifespan=lifespan,
    ready_checks={
        "db": db.ping,
        "redis": lambda: app.state.redis.ping(),
        "worker": worker_alive,
    },
)
