"""Runs a scenario's inject steps; keeps the background work (re-applied flags, held SQL
sessions) that the soft reset ends."""

import asyncio
import logging

import asyncpg

from chaos import schema as sc
from chaos.store import Store, now
from chaos.targets import ACTOR, Targets

log = logging.getLogger("chaos.actions")
REAPPLY_EVERY = 5.0


class Runner:
    def __init__(self, targets: Targets, store: Store) -> None:
        self.t = targets
        self.store = store
        self.tasks: set[asyncio.Task] = set()
        self.sessions: list[asyncpg.Connection] = []

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def stop_all(self) -> int:
        """Cancel steps still running and re-apply loops; close held SQL sessions."""
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for conn in self.sessions:
            conn.terminate()
        closed = len(self.sessions)
        self.sessions.clear()
        return closed

    async def run(self, run_id: str, scenario: sc.Scenario) -> None:
        start = scenario.start_index()
        try:
            for i, step in enumerate(scenario.inject):
                if i == start:
                    self.store.update_run(run_id, incident_start=now())
                self.store.log(run_id, f"step {i + 1}: {step.action}")
                await self.execute(run_id, step)
            self.store.update_run(run_id, status="active", injected_at=now())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.exception("run %s failed", run_id)
            self.store.log(run_id, f"failed: {exc!r}")
            self.store.update_run(run_id, status="failed", error=repr(exc), ended_at=now())

    async def execute(self, run_id: str, step) -> None:
        t = self.t
        match step:
            case sc.SetFaultFlag():
                await t.control.set_flag(step.service, step.flag, step.params)
                if step.reapply:
                    self.spawn(self._reapply(run_id, step))
            case sc.Deploy():
                result = await t.deployer.deploy(step.service, step.tag)
                self.store.log(run_id, f"deploy {step.service} {step.tag}: {result.get('health')}")
            case sc.ConfigChange():
                result = await t.deployer.config(step.service, step.key, step.value)
                self.store.log(run_id, f"config {step.service} {step.key}: {result.get('health')}")
            case sc.Scale():
                result = await t.deployer.scale(step.service, step.replicas)
                self.store.log(run_id, f"scale {step.service}: {result.get('health')}")
            case sc.FeatureFlag():
                await set_feature_flag(t, step.flag, step.enabled)
            case sc.ProviderConfig():
                values = {
                    k: v
                    for k, v in (("latency_ms", step.latency_ms), ("error_rate", step.error_rate))
                    if v is not None
                }
                await t.control.provider_config(**values)
            case sc.DockerOp():
                containers = await t.docker.containers(step.service)
                if not containers:
                    raise RuntimeError(f"no container for {step.service}")
                for c in containers:
                    await t.docker.op(c["Id"], step.op)
            case sc.SqlSession():
                conn = await asyncpg.connect(
                    t.settings.app_database_url,
                    server_settings={"application_name": step.application_name},
                )
                self.sessions.append(conn)
                await conn.execute("begin")
                for sql in step.sql:
                    await conn.execute(sql)
                # Left idle in transaction, holding whatever the statements locked.
            case sc.Wait():
                await asyncio.sleep(step.seconds)
            case sc.Ramp():
                for i, value in enumerate(step.values):
                    if i:
                        await asyncio.sleep(step.every_seconds)
                    if step.target == "provider_config":
                        param = int(value) if step.param == "latency_ms" else value
                        await t.control.provider_config(**{step.param: param})
                    else:
                        await t.control.set_flag(step.service, step.flag, {step.param: value})
                    self.store.log(run_id, f"ramp {step.param}={value}")
            case _:
                raise ValueError(f"unknown step {step!r}")

    async def _reapply(self, run_id: str, step: sc.SetFaultFlag) -> None:
        """Flags live in process memory; set it again after every restart of the service."""
        while True:
            await asyncio.sleep(REAPPLY_EVERY)
            try:
                if step.flag not in await self.t.control.flags(step.service):
                    await self.t.control.set_flag(step.service, step.flag, step.params)
                    self.store.log(run_id, f"re-applied {step.flag} on {step.service}")
            except Exception:
                continue  # service restarting or unreachable; try again


async def set_feature_flag(t: Targets, flag: str, enabled: bool) -> None:
    conn = await asyncpg.connect(t.settings.admin_database_url, timeout=10)
    try:
        async with conn.transaction():
            await conn.execute("select set_config('app.actor', $1, true)", ACTOR)
            found = await conn.fetchval(
                "update feature_flags set enabled = $2 where name = $1 returning name",
                flag,
                enabled,
            )
        if found is None:
            raise RuntimeError(f"feature flag {flag!r} does not exist")
    finally:
        await conn.close()
