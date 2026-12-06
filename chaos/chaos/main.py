"""Chaos injector API (127.0.0.1:8090, header X-Chaos-Token).

GET  /scenarios                 id, title, category, difficulty of every scenario
GET  /scenarios/{id}            the full scenario (ground truth included)
POST /scenarios/{id}/inject     start injecting; returns run_id (409 while a run is open)
GET  /runs/{run_id}             run record: status, incident_start, log, scenario snapshot
POST /reset                     soft reset to the baseline; waits for health and quiet alerts
"""

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse

from chaos import schema as sc
from chaos.actions import Runner
from chaos.reset import Reset, capture_baseline
from chaos.store import Store
from chaos.targets import Settings, Targets

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("chaos")
settings = Settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.scenarios = sc.load_dir(Path(settings.scenarios_dir))
    app.state.store = Store(settings.data_dir)
    app.state.runner = Runner(Targets.create(settings), app.state.store)
    app.state.lock = asyncio.Lock()
    try:
        captured = await capture_baseline(app.state.runner.t, app.state.store)
        log.info("baseline env captured for %s", captured)
    except Exception as exc:
        log.warning("baseline not captured at startup: %r", exc)
    yield
    await app.state.runner.stop_all()


def require_token(x_chaos_token: str = Header(default="")) -> None:
    if not settings.api_token or not hmac.compare_digest(x_chaos_token, settings.api_token):
        raise HTTPException(401, "missing or wrong X-Chaos-Token")


app = FastAPI(title="chaos", lifespan=lifespan)
api = [Depends(require_token)]


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/scenarios", dependencies=api)
async def scenarios():
    return [
        {"id": s.id, "title": s.title, "category": s.category, "difficulty": s.difficulty}
        for s in app.state.scenarios.values()
    ]


def _scenario(scenario_id: str) -> sc.Scenario:
    scenario = app.state.scenarios.get(scenario_id)
    if scenario is None:
        raise HTTPException(404, f"unknown scenario {scenario_id}")
    return scenario


@app.get("/scenarios/{scenario_id}", dependencies=api)
async def scenario(scenario_id: str):
    return _scenario(scenario_id).model_dump()


@app.post("/scenarios/{scenario_id}/inject", dependencies=api)
async def inject(scenario_id: str):
    scenario = _scenario(scenario_id)
    store: Store = app.state.store
    async with app.state.lock:
        if store.open_runs():
            raise HTTPException(409, f"run(s) still open: {store.open_runs()}; POST /reset first")
        run_id = store.create_run(scenario.id, scenario.model_dump())
        app.state.runner.spawn(app.state.runner.run(run_id, scenario))
    log.info("run %s started", run_id)
    return {"run_id": run_id}


@app.get("/runs/{run_id}", dependencies=api)
async def run(run_id: str):
    record = app.state.store.get_run(run_id)
    if record is None:
        raise HTTPException(404, "unknown run")
    return record


@app.post("/reset", dependencies=api)
async def reset():
    names = {
        step.application_name
        for s in app.state.scenarios.values()
        for step in s.inject
        if isinstance(step, sc.SqlSession)
    }
    async with app.state.lock:
        report = await Reset(app.state.runner, app.state.store, names).run()
    log.info("reset: ok=%s in %ss", report["ok"], report["seconds"])
    return JSONResponse(report, status_code=200 if report["ok"] else 503)
