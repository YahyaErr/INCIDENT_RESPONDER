"""Product feature flags from the `feature_flags` table, cached in memory for 5 seconds.

    if await features.enabled("gift_cards_enabled"): ...

Unknown flags are off. If the table cannot be read, the last known values are kept.
"""

import asyncio
import time

from common import db
from common.logging import get_logger

TTL_SECONDS = 5.0

log = get_logger("common.features")
_values: dict[str, bool] = {}
_loaded_at = float("-inf")
_lock = asyncio.Lock()


async def _refresh() -> None:
    global _values, _loaded_at
    async with _lock:
        if time.monotonic() - _loaded_at < TTL_SECONDS:
            return  # another task refreshed while we waited
        try:
            async with db.connection() as conn:
                rows = await conn.fetch("select name, enabled from feature_flags")
            _values = {r["name"]: r["enabled"] for r in rows}
        except Exception as exc:
            log.warning("feature flags refresh failed, keeping last values: %r", exc)
        _loaded_at = time.monotonic()


async def enabled(name: str) -> bool:
    if time.monotonic() - _loaded_at >= TTL_SECONDS:
        await _refresh()
    return _values.get(name, False)
