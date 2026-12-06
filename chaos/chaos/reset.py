"""Soft reset: bring the running system back to its baseline without wiping volumes.

Idempotent: every step compares the current state with the baseline and only acts on a
difference, so a second reset just waits for health and quiet alerts.
"""

import asyncio
import json
import logging
import time

import asyncpg

from chaos.actions import Runner
from chaos.store import Store, now
from chaos.targets import (
    ACTOR,
    APP_SERVICES,
    CONFIG_HASH_LABEL,
    NOT_LONG_RUNNING,
    ONEOFF_LABEL,
    SERVICE_LABEL,
    Targets,
)

log = logging.getLogger("chaos.reset")
NOTIFICATION_LISTS = ("notifications", "notifications:processing")
# Release migrations a rollback below their release leaves behind, and how to undo them.
# Matches services/orders/migrations/1.1.0/0001_orders_customer_ref.sql.
MIGRATION_REVERTS = {
    "orders/1.1.0/0001_orders_customer_ref.sql": (
        "orders",
        "1.1.0",
        "alter table orders rename column customer_ref to customer_id",
    ),
}


def _version(tag: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in tag.split("."))
    except ValueError:
        return (0,)


def _env(items: list[str]) -> dict[str, str]:
    return dict(item.partition("=")[::2] for item in items)


def _tag(info: dict) -> str:
    """Tag of an inspected container (the list API may report an image id instead)."""
    return info["Config"]["Image"].rsplit(":", 1)[-1]


def _long_running(c: dict) -> bool:
    labels = c["Labels"]
    return labels.get(ONEOFF_LABEL) != "True" and labels.get(SERVICE_LABEL) not in NOT_LONG_RUNNING


async def capture_baseline(t: Targets, store: Store) -> list[str]:
    """Record the env of containers still as compose created them (the baseline)."""
    captured = []
    for service in APP_SERVICES:
        containers = await t.docker.containers(service)
        if containers and containers[0]["Labels"].get(CONFIG_HASH_LABEL) != "deployer":
            info = await t.docker.inspect(containers[0]["Id"])
            store.set_baseline(service, info["Config"]["Env"] or [])
            captured.append(service)
    return captured


class Reset:
    def __init__(self, runner: Runner, store: Store, session_names: set[str]) -> None:
        self.runner = runner
        self.t = runner.t
        self.store = store
        self.session_names = session_names
        self.actions: list[str] = []
        self.notes: list[str] = []

    def did(self, message: str) -> None:
        log.info("reset: %s", message)
        self.actions.append(message)

    async def run(self) -> dict:
        started = time.monotonic()
        for run_id in self.store.open_runs():
            self.store.update_run(run_id, status="reset", ended_at=now())
        closed = await self.runner.stop_all()
        if closed:
            self.did(f"closed {closed} held SQL session(s)")
        await capture_baseline(self.t, self.store)
        dirty: set[str] = set()  # services whose process state must be discarded
        for step in (
            self._sessions,
            self._containers,
            self._provider,
            self._scale,
        ):
            await step()
        dirty |= await self._fault_flags()
        for step in (self._queue, self._feature_flags, self._migrations):
            await step()
        recreated = await self._tags() | await self._config()
        for service in sorted(dirty - recreated):
            for c in await self.t.docker.containers(service):
                await self.t.docker.op(c["Id"], "restart")
            self.did(f"restarted {service} (in-memory state)")
        await self._crash_loops()
        healthy, alerts = await self._wait()
        return {
            "ok": healthy and not alerts,
            "actions": self.actions,
            "notes": self.notes,
            "unhealthy": [] if healthy else await self._unhealthy(),
            "alerts": alerts,
            "seconds": round(time.monotonic() - started),
        }

    async def _sessions(self) -> None:
        if not self.session_names:
            return
        conn = await asyncpg.connect(self.t.settings.admin_database_url, timeout=10)
        try:
            n = await conn.fetchval(
                "select count(pg_terminate_backend(pid)) from pg_stat_activity"
                " where application_name = any($1::text[]) and pid <> pg_backend_pid()",
                sorted(self.session_names),
            )
        finally:
            await conn.close()
        if n:
            self.did(f"terminated {n} leftover session(s)")

    async def _containers(self) -> None:
        for c in await self.t.docker.containers():
            if not _long_running(c):
                continue
            name = c["Names"][0].lstrip("/")
            if c["State"] == "paused":
                await self.t.docker.op(c["Id"], "unpause")
                self.did(f"unpaused {name}")
            elif c["State"] in ("exited", "created", "dead"):
                await self.t.docker.op(c["Id"], "start")
                self.did(f"started {name}")

    async def _provider(self) -> None:
        s = self.t.settings
        want = {"latency_ms": s.provider_latency_ms, "error_rate": s.provider_error_rate}
        try:
            current = await self.t.control.provider_config()
        except Exception as exc:
            self.notes.append(f"provider config not reset: {exc!r}")
            return
        if {k: current.get(k) for k in want} != want:
            await self.t.control.provider_config(**want)
            self.did(f"provider config -> {want}")

    async def _scale(self) -> None:
        for service in APP_SERVICES:
            if len(await self.t.docker.containers(service)) > 1:
                await self.t.deployer.scale(service, 1)
                self.did(f"scaled {service} to 1")

    async def _fault_flags(self) -> set[str]:
        dirty = set()
        for service in APP_SERVICES:
            try:
                active = await self.t.control.flags(service)
            except Exception:
                continue  # not running: its flags are gone with the process
            if active:
                await self.t.control.clear_flags(service)
                dirty.add(service)
                self.did(f"cleared fault flags on {service}")
        return dirty

    async def _queue(self) -> None:
        """Drop malformed (non-object) jobs from the notification lists."""
        try:
            for key in NOTIFICATION_LISTS:
                for raw in await self.t.redis.lrange(key, 0, -1):
                    try:
                        ok = isinstance(json.loads(raw), dict)
                    except ValueError:
                        ok = False
                    if not ok:
                        await self.t.redis.lrem(key, 0, raw)
                        self.did(f"removed a malformed job from {key}")
        except Exception as exc:
            self.notes.append(f"queue not checked: {exc!r}")

    async def _feature_flags(self) -> None:
        """Baseline: every feature flag off (as seeded by migration 0003)."""
        conn = await asyncpg.connect(self.t.settings.admin_database_url, timeout=10)
        try:
            async with conn.transaction():
                await conn.execute("select set_config('app.actor', $1, true)", ACTOR)
                names = await conn.fetch(
                    "update feature_flags set enabled = false where enabled returning name"
                )
        finally:
            await conn.close()
        for row in names:
            self.did(f"feature flag {row['name']} -> off")

    async def _migrations(self) -> None:
        conn = await asyncpg.connect(self.t.settings.admin_database_url, timeout=10)
        try:
            for version, (service, release, sql) in MIGRATION_REVERTS.items():
                baseline = self.t.settings.baseline_tags.get(service, "0.0.0")
                if _version(baseline) >= _version(release):
                    continue
                if not await conn.fetchval(
                    "select 1 from schema_migrations where version = $1", version
                ):
                    continue
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute("delete from schema_migrations where version = $1", version)
                self.did(f"reverted migration {version}")
        finally:
            await conn.close()

    async def _tags(self) -> set[str]:
        done = set()
        for service, tag in self.t.settings.baseline_tags.items():
            containers = await self.t.docker.containers(service)
            if containers and _tag(await self.t.docker.inspect(containers[0]["Id"])) != tag:
                await self.t.deployer.deploy(service, tag)
                done.add(service)
                self.did(f"deployed {service} {tag}")
        return done

    async def _config(self) -> set[str]:
        done = set()
        for service in APP_SERVICES:
            baseline = self.store.baseline(service)
            containers = await self.t.docker.containers(service)
            if not containers:
                continue
            if baseline is None:
                self.notes.append(f"no baseline env for {service}; run `make up` once")
                continue
            current = _env((await self.t.docker.inspect(containers[0]["Id"]))["Config"]["Env"])
            want = _env(baseline)
            # One recreate per key. Reverse order reverts *_MIN before *_MAX, so a pool never
            # passes through min > max (the service would not start).
            for key in sorted(set(current) | set(want), reverse=True):
                if current.get(key) != want.get(key):
                    await self.t.deployer.config(service, key, want.get(key))
                    done.add(service)
                    self.did(f"config {service} {key} -> baseline")
        return done

    async def _crash_loops(self) -> None:
        for c in await self.t.docker.containers():
            if _long_running(c) and c["State"] == "restarting":
                await self.t.docker.op(c["Id"], "restart")
                self.did(f"restarted {c['Names'][0].lstrip('/')} (was crash-looping)")

    async def _unhealthy(self) -> list[str]:
        out = []
        for c in await self.t.docker.containers():
            if not _long_running(c):
                continue
            info = await self.t.docker.inspect(c["Id"])
            state = info["State"]
            health = (state.get("Health") or {}).get("Status")
            if state["Status"] != "running" or health not in (None, "healthy"):
                out.append(f"{c['Names'][0].lstrip('/')}: {health or state['Status']}")
        return out

    async def _wait(self) -> tuple[bool, list[str]]:
        """Until every container is healthy and no non-info alert is pending or firing."""
        deadline = time.monotonic() + self.t.settings.reset_timeout
        healthy, alerts = False, ["(not checked)"]
        while time.monotonic() < deadline:
            healthy = not await self._unhealthy()
            try:
                alerts = sorted(
                    f"{a['labels']['alertname']}{{service={a['labels'].get('service', '')}}}"
                    f" {a['state']}"
                    for a in await self.t.alerts()
                    if a["labels"].get("severity") != "info"
                )
            except Exception as exc:
                alerts = [f"prometheus unreachable: {exc!r}"]
            if healthy and not alerts:
                break
            await asyncio.sleep(5)
        return healthy, alerts
