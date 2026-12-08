"""Deployer: rolls out service releases, config changes and scaling; keeps the change history.

POST /deploy  {service, tag, actor, message}         recreate the service on a new image tag
POST /config  {service, key, value, actor, message}  change one env value, recreate
POST /scale   {service, replicas, actor, message}    add/remove replicas
GET  /deploys?service=&since=                        deploys, config, scaling + feature flags
GET  /images?service=                                release tags available locally
GET  /migrations?service=&from=&to=                  release migrations applied between two tags

Write endpoints (POST) require header X-Deployer-Token = DEPLOYER_WRITE_TOKEN; only the chaos
injector, the executor and the host's `make deploy` hold it. GET endpoints are open to whoever
can reach the deployer (control network, 127.0.0.1).
"""

import asyncio
import hmac
import re
from contextlib import asynccontextmanager
from datetime import datetime

import asyncpg
from fastapi import Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from common.app import create_app
from common.config import BaseServiceSettings
from common.logging import get_logger
from deployer import docker as dk
from deployer.history import History, mask, parse_since


class Settings(BaseServiceSettings):
    docker_url: str = "http://docker-proxy:2375"
    compose_project: str = "incident-responder"
    image_prefix: str = "incident-lab"
    admin_database_url: str = ""
    data_dir: str = "/data"
    health_timeout: float = 60.0
    deployer_write_token: str = ""


SERVICES = {"gateway", "orders", "inventory", "payments", "notifier", "mock-provider"}
# The gateway publishes a host port, so it cannot have more than one replica.
SCALABLE = SERVICES - {"gateway"}
MIGRATIONS_DIR = "/app/migrations"

TAG = re.compile(r"^\d+\.\d+\.\d+$")

settings = Settings()
log = get_logger("deployer")
_lock = asyncio.Lock()


def require_write_token(x_deployer_token: str = Header(default="")) -> None:
    """POST endpoints only. Without a configured token every write is refused."""
    want = settings.deployer_write_token
    if not want or not hmac.compare_digest(x_deployer_token.encode(), want.encode()):
        raise HTTPException(401, "missing or invalid X-Deployer-Token")


class DeployIn(BaseModel):
    service: str
    tag: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    actor: str = "unknown"
    message: str = ""


class ConfigIn(BaseModel):
    service: str
    key: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    value: str | None  # null removes the key
    actor: str = "unknown"
    message: str = ""


class ScaleIn(BaseModel):
    service: str
    replicas: int = Field(ge=1, le=6)
    actor: str = "unknown"
    message: str = ""


@asynccontextmanager
async def lifespan(app):
    app.state.docker = dk.Docker(settings.docker_url, settings.compose_project)
    app.state.history = History(settings.data_dir)
    yield
    await app.state.docker.aclose()


app = create_app(settings, lifespan=lifespan, ready_checks={"docker": lambda: _docker().ping()})


def _docker() -> dk.Docker:
    return app.state.docker


def _history() -> History:
    return app.state.history


def _version(tag: str) -> tuple[int, ...]:
    return tuple(int(x) for x in tag.split("."))


async def _service_containers(service: str) -> list[dict]:
    if service not in SERVICES:
        raise HTTPException(400, f"unknown service {service!r}; one of {sorted(SERVICES)}")
    found = await _docker().containers(service)
    if not found:
        raise HTTPException(409, f"{service} has no containers")
    return found


async def _apply_migrations(service: str, files: dict[str, str], tag: str) -> list[str]:
    """Apply release migrations (<release>/<file>.sql, release <= tag) not applied yet."""
    wanted = sorted(
        (path for path in files if path.endswith(".sql") and "/" in path),
        key=lambda p: (_version(p.split("/")[0]), p),
    )
    wanted = [p for p in wanted if _version(p.split("/")[0]) <= _version(tag)]
    if not wanted:
        return []
    applied = []
    conn = await asyncpg.connect(settings.admin_database_url)
    try:
        for path in wanted:
            version = f"{service}/{path}"
            if await conn.fetchval("select 1 from schema_migrations where version = $1", version):
                continue
            async with conn.transaction():
                await conn.execute(files[path])
                await conn.execute("insert into schema_migrations (version) values ($1)", version)
            applied.append(version)
            log.info("migration applied: %s", version)
    finally:
        await conn.close()
    return applied


async def _recreate(
    service: str, containers: list[dict], image_ref: str, env_change: dict | None, tag: str | None
) -> tuple[list[str], str]:
    """Replace every replica. Returns (migrations applied, health after)."""
    d = _docker()
    image = await d.image(image_ref)
    if image is None:
        raise HTTPException(400, f"image {image_ref} does not exist")
    migrations: list[str] = []
    health = "healthy"
    for i, summary in enumerate(containers):
        old = await d.inspect(summary["Id"])
        name = old["Name"].lstrip("/")
        env = dk.compose_env(old, await d.image(old["Config"]["Image"]))
        for key, value in (env_change or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        number = int(old["Config"]["Labels"].get(dk.NUMBER_LABEL, "1"))
        body = dk.create_body(old, image_ref, image["Id"], env, name, number)
        new_id = await d.create(f"{name}-next", body)
        if i == 0 and tag is not None:
            files = await d.read_dir(new_id, MIGRATIONS_DIR)
            try:
                migrations = await _apply_migrations(service, files, tag)
            except Exception:
                await d.remove(new_id)
                raise
        await d.stop(old["Id"])
        await d.rename(old["Id"], f"{name}-prev")
        await d.rename(new_id, name)
        await d.start(new_id)
        state = await d.wait_healthy(new_id, settings.health_timeout)
        await d.remove(old["Id"])
        if state != "healthy":
            health = state
    return migrations, health


def _version_of(container: dict) -> str:
    return container["Image"].rsplit(":", 1)[-1]


async def _run(kind: str, service: str, actor: str, message: str, fields: dict, work) -> dict:
    hist = _history()
    change_id = hist.start(kind, service, actor, message, **fields)
    try:
        result = await work()
    except HTTPException as exc:
        hist.finish(change_id, "failed", error=str(exc.detail))
        raise
    except Exception as exc:
        log.error("%s %s failed: %r", kind, service, exc, exc_info=exc)
        row = hist.finish(change_id, "failed", error=repr(exc))
        raise HTTPException(500, {"error": repr(exc), "change": row}) from exc
    row = hist.finish(change_id, "succeeded", **result)
    log.info("%s %s by %s: %s (health=%s)", kind, service, actor, message, row.get("health"))
    return row


@app.post("/deploy", dependencies=[Depends(require_write_token)])
async def deploy(body: DeployIn):
    async with _lock:
        containers = await _service_containers(body.service)
        current = _version_of(containers[0])
        image_ref = f"{settings.image_prefix}/{body.service}:{body.tag}"
        message = body.message or f"{body.service}: release {body.tag}"

        async def work():
            migrations, health = await _recreate(
                body.service, containers, image_ref, None, body.tag
            )
            return {"migrations": migrations, "health": health}

        fields = {"from_version": current, "to_version": body.tag}
        return await _run("deploy", body.service, body.actor, message, fields, work)


@app.post("/config", dependencies=[Depends(require_write_token)])
async def config(body: ConfigIn):
    async with _lock:
        containers = await _service_containers(body.service)
        old = await _docker().inspect(containers[0]["Id"])
        env = dk.compose_env(old, await _docker().image(old["Config"]["Image"]))
        before = env.get(body.key)
        diff = {body.key: {"old": mask(body.key, before), "new": mask(body.key, body.value)}}
        message = body.message or f"{body.service}: update {body.key}"
        version = _version_of(containers[0])

        async def work():
            _, health = await _recreate(
                body.service, containers, containers[0]["Image"], {body.key: body.value}, None
            )
            return {"health": health}

        fields = {"from_version": version, "to_version": version, "config_diff": diff}
        return await _run("config", body.service, body.actor, message, fields, work)


@app.post("/scale", dependencies=[Depends(require_write_token)])
async def scale(body: ScaleIn):
    if body.service not in SCALABLE:
        raise HTTPException(400, f"{body.service} cannot be scaled")
    async with _lock:
        containers = await _service_containers(body.service)
        current = len(containers)
        message = body.message or f"{body.service}: scale to {body.replicas}"

        async def work():
            d = _docker()
            health = "healthy"
            if body.replicas > current:
                template = await d.inspect(containers[0]["Id"])
                image = await d.image(template["Config"]["Image"])
                env = dk.compose_env(template, image)
                for n in range(current + 1, body.replicas + 1):
                    name = f"{settings.compose_project}-{body.service}-{n}"
                    req = dk.create_body(
                        template, template["Config"]["Image"], image["Id"], env, name, n
                    )
                    cid = await d.create(name, req)
                    await d.start(cid)
                    state = await d.wait_healthy(cid, settings.health_timeout)
                    if state != "healthy":
                        health = state
            for extra in containers[body.replicas :]:
                await d.remove(extra["Id"])
            return {"health": health}

        fields = {"replicas_from": current, "replicas_to": body.replicas}
        return await _run("scale", body.service, body.actor, message, fields, work)


def _onoff(value: bool | None) -> str:
    return "(none)" if value is None else ("on" if value else "off")


async def _flag_changes(since: str | None) -> list[dict]:
    conn = await asyncpg.connect(settings.admin_database_url, timeout=5)
    try:
        rows = await conn.fetch(
            "select c.id, c.flag, c.old_value, c.new_value, c.actor, c.changed_at, f.owner"
            " from feature_flag_changes c left join feature_flags f on f.name = c.flag"
            " where $1::timestamptz is null or c.changed_at >= $1::timestamptz"
            " order by c.changed_at desc",
            datetime.fromisoformat(since) if since else None,
        )
    finally:
        await conn.close()
    return [
        {
            "kind": "feature_flag",
            "service": (r["owner"] or "").removeprefix("team-") or None,
            "flag": r["flag"],
            "from_value": r["old_value"],
            "to_value": r["new_value"],
            "actor": r["actor"],
            "message": f"{r['flag']}: {_onoff(r['old_value'])} -> {_onoff(r['new_value'])}",
            "time": r["changed_at"].isoformat(timespec="seconds"),
        }
        for r in rows
    ]


@app.get("/deploys")
async def deploys(service: str | None = None, since: str | None = None):
    service = service or None
    try:
        cutoff = parse_since(since)
    except ValueError as exc:
        raise HTTPException(400, "since must be ISO-8601 or like 30m, 2h, 1d") from exc
    items = _history().list(service, cutoff)
    notes = []
    try:
        flags = await _flag_changes(cutoff)
        items += [f for f in flags if service is None or f["service"] == service]
    except Exception as exc:
        log.warning("feature flag history unavailable: %r", exc)
        notes.append(f"feature flag history unavailable: {exc!r}")
    items.sort(key=lambda x: x["time"], reverse=True)
    return {"changes": items, "notes": notes}


@app.get("/images")
async def images(service: str):
    """Release tags of a service's image that exist locally (a rollback target must be one)."""
    if service not in SERVICES:
        raise HTTPException(400, f"unknown service {service!r}; one of {sorted(SERVICES)}")
    repo = f"{settings.image_prefix}/{service}"
    found = await _docker().images(repo)
    tags = sorted(
        {
            ref.split(":", 1)[1]
            for img in found
            for ref in img.get("RepoTags") or []
            if ref.startswith(f"{repo}:") and TAG.match(ref.split(":", 1)[1])
        },
        key=_version,
    )
    return {"service": service, "tags": tags}


@app.get("/migrations")
async def migrations(service: str, from_: str = Query(alias="from"), to: str = Query()) -> dict:
    """Release migrations of `service` applied to the database for releases in (lower, upper] of
    the two tags. Non-empty for a rollback means it would run against a schema it does not know
    (a rollback never undoes a migration). Source: schema_migrations (what was really applied)."""
    if service not in SERVICES:
        raise HTTPException(400, f"unknown service {service!r}; one of {sorted(SERVICES)}")
    if not (TAG.match(from_) and TAG.match(to)):
        raise HTTPException(400, "from and to must be x.y.z tags")
    lo, hi = sorted((_version(from_), _version(to)))
    conn = await asyncpg.connect(settings.admin_database_url, timeout=5)
    try:
        rows = await conn.fetch(
            "select version, applied_at from schema_migrations where version like $1"
            " order by applied_at",
            f"{service}/%",
        )
    finally:
        await conn.close()
    found = []
    for r in rows:
        parts = r["version"].split("/")
        if len(parts) == 3 and TAG.match(parts[1]) and lo < _version(parts[1]) <= hi:
            found.append(
                {
                    "version": r["version"],
                    "release": parts[1],
                    "applied_at": r["applied_at"].isoformat(timespec="seconds"),
                }
            )
    return {"service": service, "from": from_, "to": to, "migrations": found}
