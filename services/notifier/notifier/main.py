import asyncio
import json
from contextlib import asynccontextmanager

import redis.asyncio as aioredis

from common import db
from common.app import create_app
from common.config import BaseServiceSettings
from common.logging import get_logger


class Settings(BaseServiceSettings):
    redis_url: str = "redis://redis:6379/0"


settings = Settings()
log = get_logger("notifier")


async def worker(redis: aioredis.Redis) -> None:
    while True:
        try:
            item = await redis.blpop(["notifications"], timeout=1)
            if item is None:
                continue
            _, raw = item
            payload = json.loads(raw)
            await asyncio.sleep(0.05)  # simulate sending an email
            async with db.connection() as conn:
                await conn.execute(
                    "insert into notifications (order_id, status) values ($1, 'sent')",
                    payload["order_id"],
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error(
                "worker: processing failed (job=%s): %r", locals().get("raw"), exc, exc_info=exc
            )
            await asyncio.sleep(1)


@asynccontextmanager
async def lifespan(app):
    await db.init_pool(settings)
    app.state.redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    app.state.worker = asyncio.create_task(worker(app.state.redis))
    yield
    app.state.worker.cancel()
    await asyncio.gather(app.state.worker, return_exceptions=True)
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
