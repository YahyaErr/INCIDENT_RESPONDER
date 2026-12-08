"""Clients for everything the injector touches: control ports, the deployer, Docker (through its
own socket proxy), Postgres, Redis and Prometheus."""

import json
import os
from dataclasses import dataclass, field

import asyncpg
import httpx
import redis.asyncio as aioredis

ACTOR = "ci-pipeline"
APP_SERVICES = ["gateway", "orders", "inventory", "payments", "notifier", "mock-provider"]
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
ONEOFF_LABEL = "com.docker.compose.oneoff"
CONFIG_HASH_LABEL = "com.docker.compose.config-hash"
# Containers that are not long-running parts of the system.
NOT_LONG_RUNNING = {"migrate", "k6"}


@dataclass
class Settings:
    project: str = os.environ.get("COMPOSE_PROJECT", "incident-responder")
    docker_url: str = os.environ.get("DOCKER_URL", "http://chaos-docker-proxy:2375")
    deployer_url: str = os.environ.get("DEPLOYER_URL", "http://deployer:8000")
    deployer_write_token: str = os.environ.get("DEPLOYER_WRITE_TOKEN", "")
    prometheus_url: str = os.environ.get("PROMETHEUS_URL", "http://prometheus:9090")
    redis_url: str = os.environ.get("REDIS_URL", "redis://redis:6379/0")
    admin_database_url: str = os.environ.get("ADMIN_DATABASE_URL", "")
    app_database_url: str = os.environ.get("APP_DATABASE_URL", "")
    control_token: str = os.environ.get("CONTROL_TOKEN", "")
    data_dir: str = os.environ.get("DATA_DIR", "/data")
    scenarios_dir: str = os.environ.get("SCENARIOS_DIR", "/app/scenarios")
    api_token: str = os.environ.get("CHAOS_TOKEN", "")
    provider_latency_ms: int = int(os.environ.get("PROVIDER_LATENCY_MS", "50"))
    provider_error_rate: float = float(os.environ.get("PROVIDER_ERROR_RATE", "0"))
    reset_timeout: float = float(os.environ.get("RESET_TIMEOUT", "600"))
    baseline_tags: dict[str, str] = field(
        default_factory=lambda: {
            s: os.environ[f"{s.upper().replace('-', '_')}_TAG"]
            for s in APP_SERVICES
            if f"{s.upper().replace('-', '_')}_TAG" in os.environ
        }
    )


class TargetError(RuntimeError):
    pass


def _check(r: httpx.Response, what: str) -> httpx.Response:
    if r.status_code >= 400:
        raise TargetError(f"{what} -> {r.status_code}: {r.text[:400]}")
    return r


class Control:
    """Control port 9001 of an app service (fault flags; mock-provider /admin/config)."""

    def __init__(self, token: str) -> None:
        self.http = httpx.AsyncClient(headers={"X-Control-Token": token}, timeout=5.0)

    def _url(self, service: str, path: str) -> str:
        return f"http://{service}:9001{path}"

    async def flags(self, service: str) -> dict:
        r = await self.http.get(self._url(service, "/flags"))
        return _check(r, f"{service} GET /flags").json()["active"]

    async def set_flag(self, service: str, name: str, params: dict) -> None:
        r = await self.http.post(
            self._url(service, "/flags"), json={"name": name, "params": params}
        )
        _check(r, f"{service} set {name}")

    async def clear_flags(self, service: str) -> None:
        _check(await self.http.delete(self._url(service, "/flags")), f"{service} clear flags")

    async def provider_config(self, **values) -> dict:
        r = await self.http.post(self._url("mock-provider", "/admin/config"), json=values)
        return _check(r, "provider config").json()


class Deployer:
    def __init__(self, base_url: str, write_token: str) -> None:
        self.http = httpx.AsyncClient(
            base_url=base_url, timeout=400.0, headers={"X-Deployer-Token": write_token}
        )

    async def _post(self, path: str, body: dict) -> dict:
        r = await self.http.post(path, json={**body, "actor": ACTOR})
        return _check(r, f"deployer {path} {body}").json()

    async def deploy(self, service: str, tag: str) -> dict:
        return await self._post("/deploy", {"service": service, "tag": tag})

    async def config(self, service: str, key: str, value: str | None) -> dict:
        return await self._post("/config", {"service": service, "key": key, "value": value})

    async def scale(self, service: str, replicas: int) -> dict:
        return await self._post("/scale", {"service": service, "replicas": replicas})


class Docker:
    """Docker Engine API through chaos-docker-proxy (list, inspect, start/stop/kill/pause)."""

    def __init__(self, base_url: str, project: str) -> None:
        self.http = httpx.AsyncClient(base_url=base_url, timeout=60.0)
        self.project = project

    async def containers(self, service: str | None = None) -> list[dict]:
        labels = [f"{PROJECT_LABEL}={self.project}"]
        if service:
            labels.append(f"{SERVICE_LABEL}={service}")
        r = await self.http.get(
            "/containers/json", params={"all": "1", "filters": json.dumps({"label": labels})}
        )
        items = _check(r, "list containers").json()
        items = [c for c in items if not c["Names"][0].endswith(("-next", "-prev"))]
        return sorted(items, key=lambda c: c["Names"][0])

    async def inspect(self, cid: str) -> dict:
        return _check(await self.http.get(f"/containers/{cid}/json"), f"inspect {cid}").json()

    async def op(self, cid: str, op: str) -> None:
        r = await self.http.post(f"/containers/{cid}/{op}")
        if r.status_code not in (204, 304):
            _check(r, f"{op} {cid}")


async def admin_conn(settings: Settings) -> asyncpg.Connection:
    return await asyncpg.connect(settings.admin_database_url, timeout=10)


@dataclass
class Targets:
    settings: Settings
    control: Control
    deployer: Deployer
    docker: Docker
    redis: aioredis.Redis
    prometheus: httpx.AsyncClient

    @classmethod
    def create(cls, settings: Settings) -> "Targets":
        return cls(
            settings=settings,
            control=Control(settings.control_token),
            deployer=Deployer(settings.deployer_url, settings.deployer_write_token),
            docker=Docker(settings.docker_url, settings.project),
            redis=aioredis.from_url(settings.redis_url, decode_responses=True),
            prometheus=httpx.AsyncClient(base_url=settings.prometheus_url, timeout=10.0),
        )

    async def alerts(self) -> list[dict]:
        r = await self.prometheus.get("/api/v1/alerts")
        return _check(r, "prometheus alerts").json()["data"]["alerts"]
