import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager

import redis.asyncio as aioredis
from prometheus_client import Counter, Gauge, Histogram

from common import control, db, tracing
from common.app import create_app
from common.config import BaseServiceSettings
from common.logging import get_logger
from common.metrics import LATENCY_BUCKETS, SERVICE

QUEUE = "notifications"
# Reliable-queue pattern: a job moves here while it is being handled and is removed when done.
# Jobs left here by a process that died are put back at the head of QUEUE on startup.
PROCESSING = "notifications:processing"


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
    order_id = payload["order_id"]
    token = tracing.trace_id_var.set(payload.get("trace_id"))
    try:
        await asyncio.sleep(0.05)  # stands in for the e-mail provider call
        async with db.connection() as conn:
            await conn.execute(
                "insert into notifications (order_id, status) values ($1, 'sent')", order_id
            )
        log.info("notification sent for order %s", order_id)
    finally:
        tracing.trace_id_var.reset(token)


def _order_ref(raw: str):
    """Order id of a job, for log context."""
    return json.loads(raw).get("order_id")


async def recover_in_flight(redis: aioredis.Redis) -> None:
    moved = 0
    while await redis.lmove(PROCESSING, QUEUE, "RIGHT", "LEFT") is not None:
        moved += 1
    if moved:
        log.warning("requeued %s in-flight job(s) from a previous run", moved)


async def worker(redis: aioredis.Redis) -> None:
    recovered = False
    while True:
        if control.get("stuck_consumer") is not None:
            await asyncio.sleep(1)
            continue
        raw = None
        try:
            if not recovered:
                await recover_in_flight(redis)
                recovered = True
            raw = await redis.blmove(QUEUE, PROCESSING, timeout=1, src="LEFT", dest="RIGHT")
            if raw is None:
                continue
            start = time.perf_counter()
            await handle(raw)
            JOB_DURATION.labels(SERVICE).observe(time.perf_counter() - start)
            JOBS_PROCESSED.labels(SERVICE, "ok").inc()
            LAST_JOB.labels(SERVICE).set(time.time())
            await redis.lrem(PROCESSING, 1, raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            JOBS_PROCESSED.labels(SERVICE, "error").inc()
            if raw is None:
                log.error("worker: queue read failed: %r", exc, exc_info=exc)
            else:
                log.error("worker: job for order %s failed: %r", _order_ref(raw), exc, exc_info=exc)
                await redis.lrem(PROCESSING, 1, raw)
            await asyncio.sleep(1)


def _on_worker_exit(task: asyncio.Task) -> None:
    """Fail fast: if the worker dies, exit so the container restarts."""
    if task.cancelled() or task.exception() is None:
        return
    exc = task.exception()
    log.critical("notification worker crashed: %r", exc, exc_info=exc)
    for handler in logging.getLogger().handlers:
        handler.flush()
    os._exit(1)


async def _enqueue_legacy_job(params: dict) -> None:
    """A job in the old positional format, as an older producer build wrote them."""
    async with db.connection() as conn:
        order_id = await conn.fetchval("select max(id) from orders")
    await app.state.redis.lpush(QUEUE, json.dumps([order_id or 1, "paid", tracing.new_trace_id()]))


control.register("stuck_consumer")
control.register("poison_job_crash", on_set=_enqueue_legacy_job)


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
    app.state.worker.add_done_callback(_on_worker_exit)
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
