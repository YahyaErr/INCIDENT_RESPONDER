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
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import PlainTextResponse
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from agent.alerts import parse_webhook
from agent.config import DEFAULT_MODEL, MODEL_VARS, Config
from agent.graph import build_graph
from agent.llm import gemini
from agent.nodes import assemble
from agent.orchestrator import DecisionError, Orchestrator, Settings
from agent.stages import Deps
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
    read_gateway_url: str = "http://read-gateway:8080"
    executor_url: str = "http://executor:8092"
    catalog_dir: str = "/catalog"
    agent_model: str = DEFAULT_MODEL  # default for every stage
    model_triage: str = ""
    model_investigate: str = ""
    model_root_cause: str = ""
    model_plan: str = ""
    model_postmortem: str = ""
    llm_timeout_s: float = 180
    llm_retries: int = 4
    agent_max_incident_tokens: int = 1_500_000
    policy_min_confidence: float = 0.7
    verify_interval_s: float = 15
    verify_hold_min: float = 3
    verify_timeout_min: float = 10

    def config(self) -> Config:
        chosen = {
            "MODEL_TRIAGE": self.model_triage,
            "MODEL_INVESTIGATE": self.model_investigate,
            "MODEL_ROOT_CAUSE": self.model_root_cause,
            "MODEL_PLAN": self.model_plan,
            "MODEL_POSTMORTEM": self.model_postmortem,
        }
        return Config(
            models={stage: chosen[var] or self.agent_model for stage, var in MODEL_VARS.items()},
            max_incident_tokens=self.agent_max_incident_tokens,
            llm_timeout_s=self.llm_timeout_s,
            llm_retries=self.llm_retries,
            min_confidence=self.policy_min_confidence,
            verify_interval_s=self.verify_interval_s,
            verify_hold_s=self.verify_hold_min * 60,
            verify_timeout_s=self.verify_timeout_min * 60,
            responder_id=f"agent-{self.agent_mode}",
        )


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
    config = settings.config()
    # Reads go to the read gateway, dry runs and approved actions to the executor; the model API
    # through HTTPS_PROXY (egress-proxy). Nothing else is reachable from the responder.
    gateway = httpx.AsyncClient(base_url=settings.read_gateway_url, timeout=35)
    executor = httpx.AsyncClient(base_url=settings.executor_url, timeout=400)
    deps = Deps(
        store=store,
        config=config,
        catalog_dir=Path(settings.catalog_dir),
        gateway=gateway,
        executor=executor,
        model_factory=lambda stage, name: gemini(stage, name, config),
    )
    log.info("models: %s", ", ".join(f"{k}={v}" for k, v in config.models.items()))
    graph = build_graph(assemble(store, mode, deps=deps), mode).compile(checkpointer=saver)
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
        await gateway.aclose()
        await executor.aclose()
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


@app.get("/incidents/{incident_id}/postmortem", response_class=PlainTextResponse)
async def postmortem(incident_id: str) -> str:
    """The latest postmortem (markdown) of a closed incident: make postmortem id=."""
    written = await app.state.store.events(incident_id, ["postmortem_written"])
    if not written or not written[-1]["payload"].get("markdown"):
        raise HTTPException(404, "no postmortem for this incident (yet)")
    return written[-1]["payload"]["markdown"]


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
