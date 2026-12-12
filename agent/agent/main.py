"""Orchestrator service (FastAPI) in the responder container.

POST /alerts                       Alertmanager webhook (via read-gateway /hooks/alerts)
GET  /alerts                       the last webhooks received (make alerts)
GET  /incidents[?limit=]           newest first
GET  /incidents/{id}               the incident and its events
GET  /proposals[?status=pending]
GET  /proposals/{id}               the proposal and what the agent concluded
POST /proposals/{id}/decision      {"decision": "approve", "approver", "tokens": [...]}
                                   {"decision": "reject", "approver", "reason"}
The host reaches the proposal routes only, through approval-gateway on 127.0.0.1:8095.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from agent.alerts import parse_webhook
from agent.graph import build_graph
from agent.nodes import assemble
from agent.orchestrator import DecisionError, Orchestrator, Settings
from agent.store import Store
from common.app import create_app
from common.config import BaseServiceSettings
from common.logging import get_logger

log = get_logger("agent")


class AgentSettings(BaseServiceSettings):
    service_name: str = "agent"
    ops_database_url: str = ""
    agent_mode: str = "staged"
    approval_timeout_min: float = 15
    correlation_window_min: float = 15
    recursion_limit: int = 200


settings = AgentSettings()
received: deque[dict[str, Any]] = deque(maxlen=200)


@asynccontextmanager
async def lifespan(app):
    if settings.agent_mode not in ("staged", "single"):
        raise RuntimeError(f"AGENT_MODE must be staged or single, not {settings.agent_mode!r}")
    store_pool = AsyncConnectionPool(settings.ops_database_url, min_size=1, max_size=4, open=False)
    # The checkpointer needs autocommit connections with dict rows (langgraph-checkpoint-postgres).
    saver_pool = AsyncConnectionPool(
        settings.ops_database_url,
        min_size=1,
        max_size=4,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    await store_pool.open(wait=True, timeout=30)
    await saver_pool.open(wait=True, timeout=30)
    store = Store(store_pool)
    applied = await store.migrate()
    if applied:
        log.info("incident store migrations applied: %s", ", ".join(applied))
    saver = AsyncPostgresSaver(saver_pool)
    await saver.setup()
    mode = settings.agent_mode
    graph = build_graph(assemble(store, mode), mode).compile(checkpointer=saver)
    orch = Orchestrator(
        store,
        graph,
        Settings(
            mode=mode,
            approval_timeout_min=settings.approval_timeout_min,
            correlation_window_min=settings.correlation_window_min,
            recursion_limit=settings.recursion_limit,
        ),
    )
    app.state.store, app.state.orch = store, orch
    resumed = await orch.recover()
    if resumed:
        log.info("resuming open incidents: %s", ", ".join(resumed))
    tasks = [asyncio.create_task(orch.worker()), asyncio.create_task(orch.timeout_loop())]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await saver_pool.close()
        await store_pool.close()


async def _db_ready() -> None:
    async with app.state.store.pool.connection() as conn:
        await conn.execute("select 1")


app = create_app(settings, lifespan=lifespan, ready_checks={"ops_db": _db_ready})


@app.post("/alerts")
async def alerts_webhook(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "body must be JSON") from exc
    alerts = parse_webhook(body if isinstance(body, dict) else {})
    received.append(
        {"received_at": datetime.now(UTC).isoformat(), "alerts": [a.record() for a in alerts]}
    )
    results = await app.state.orch.receive(alerts)
    return {"received": len(alerts), "results": results}


@app.get("/alerts")
async def alerts_received() -> list[dict[str, Any]]:
    return list(received)


@app.get("/incidents")
async def incidents(limit: int = 50) -> Any:
    return jsonable_encoder(await app.state.store.incidents(min(max(limit, 1), 500)))


@app.get("/incidents/{incident_id}")
async def incident(incident_id: str) -> Any:
    row = await app.state.store.incident(incident_id)
    if not row:
        raise HTTPException(404, "unknown incident")
    events = await app.state.store.events(incident_id)
    return jsonable_encoder({"incident": row, "events": events})


@app.get("/proposals")
async def proposals(status: str | None = None) -> Any:
    if status not in (None, "pending", "approved", "rejected", "timeout"):
        raise HTTPException(422, "status must be pending, approved, rejected or timeout")
    return jsonable_encoder(await app.state.store.proposals(status))


@app.get("/proposals/{proposal_id}")
async def proposal(proposal_id: str) -> Any:
    row = await app.state.store.proposal(proposal_id)
    if not row:
        raise HTTPException(404, "unknown proposal")
    orch: Orchestrator = app.state.orch
    snapshot = await orch.graph.aget_state(orch.config(row["incident_id"]))
    values = snapshot.values or {}
    context = {k: values.get(k) for k in ("triage", "hypotheses", "plan", "evidence", "alerts")}
    return jsonable_encoder({"proposal": row, "context": context})


@app.post("/proposals/{proposal_id}/decision", status_code=202)
async def decide(proposal_id: str, request: Request) -> Any:
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "body must be JSON") from exc
    try:
        return await app.state.orch.decide(proposal_id, body if isinstance(body, dict) else {})
    except DecisionError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
