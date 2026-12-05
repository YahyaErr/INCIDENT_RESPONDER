"""Temporary Alertmanager webhook receiver (replaced by the agent in Phase 5).

POST /alerts receives a webhook payload, logs it as JSON and keeps the last 200 in memory.
GET /alerts returns them, oldest first.
"""

from collections import deque
from datetime import UTC, datetime
from typing import Any

from common.app import create_app
from common.config import BaseServiceSettings
from common.logging import get_logger

settings = BaseServiceSettings()
log = get_logger("alert_sink")
received: deque[dict[str, Any]] = deque(maxlen=200)
app = create_app(settings)


@app.post("/alerts")
async def receive(payload: dict[str, Any]) -> dict[str, int]:
    entry = {"received_at": datetime.now(UTC).isoformat(timespec="seconds"), "payload": payload}
    received.append(entry)
    names = sorted({a.get("labels", {}).get("alertname", "?") for a in payload.get("alerts", [])})
    log.info("alert webhook: %s %s", payload.get("status"), ",".join(names), extra={"data": entry})
    return {"stored": len(received)}


@app.get("/alerts")
async def list_alerts() -> list[dict[str, Any]]:
    return list(received)
