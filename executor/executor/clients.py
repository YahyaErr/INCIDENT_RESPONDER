"""Outgoing calls. Every call has a timeout; nothing runs a shell.

- DockerExec: socket-proxy-exec, which allows only GET /containers/json and, for names of
  restartable services only, GET /containers/<name>/json, POST /containers/<name>/restart|start.
- Deployer: rollback/scale/set_config with X-Deployer-Token; reads /images, /deploys, /migrations.
- Postgres: responder_signal (pg_terminate) and flag_writer (toggle_flag), one short-lived
  connection at a time per role (their connection limits are 1 and 2).
"""

import asyncio
import json
from contextlib import asynccontextmanager
from urllib.parse import quote

import asyncpg
import httpx

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
NUMBER_LABEL = "com.docker.compose.container-number"


class UpstreamError(RuntimeError):
    def __init__(self, what: str, status: int | None, text: str) -> None:
        super().__init__(f"{what} -> {status}: {text[:300]}")
        self.status = status
        self.text = text


class DockerExec:
    def __init__(self, base_url: str, project: str) -> None:
        self.http = httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(30.0, connect=3.0))
        self.project = project

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _call(self, method: str, path: str, **kw) -> httpx.Response:
        r = await self.http.request(method, path, **kw)
        if r.status_code >= 400:
            raise UpstreamError(f"docker {method} {path}", r.status_code, r.text)
        return r

    async def ping(self) -> None:
        await self.containers("gateway")

    async def containers(self, service: str) -> list[dict]:
        """Containers of a compose service (running or not), by replica number. Names of
        containers a deploy is replacing (-next/-prev) are skipped."""
        filters = {"label": [f"{PROJECT_LABEL}={self.project}", f"{SERVICE_LABEL}={service}"]}
        r = await self._call(
            "GET", "/containers/json", params={"all": "1", "filters": json.dumps(filters)}
        )
        items = []
        for c in r.json():
            name = c["Names"][0].lstrip("/")
            if name.endswith(("-next", "-prev")):
                continue
            items.append({**c, "name": name})
        return sorted(items, key=lambda c: int(c["Labels"].get(NUMBER_LABEL, "1")))

    async def inspect(self, name: str) -> dict:
        return (await self._call("GET", f"/containers/{quote(name, safe='')}/json")).json()

    async def restart(self, name: str) -> None:
        await self._call("POST", f"/containers/{quote(name, safe='')}/restart", params={"t": "10"})

    async def start(self, name: str) -> None:
        r = await self.http.post(f"/containers/{quote(name, safe='')}/start")
        if r.status_code not in (204, 304):
            raise UpstreamError(f"docker start {name}", r.status_code, r.text)

    async def wait_healthy(self, name: str, timeout: float) -> str:
        """'healthy' (or running without a healthcheck), else the last state seen."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        status = "unknown"
        while loop.time() < deadline:
            state = (await self.inspect(name))["State"]
            health = (state.get("Health") or {}).get("Status")
            status = health or state["Status"]
            if status == "healthy" or (health is None and state["Status"] == "running"):
                return "healthy"
            await asyncio.sleep(1)
        return status


def container_view(info: dict) -> dict:
    """What before/after records about a container (from an inspect result)."""
    state = info["State"]
    return {
        "name": info["Name"].lstrip("/"),
        "image": info["Config"]["Image"],
        "status": state["Status"],
        "health": (state.get("Health") or {}).get("Status"),
        "started_at": state.get("StartedAt"),
        "restart_count": info.get("RestartCount", 0),
    }


def container_env(info: dict) -> dict[str, str]:
    out = {}
    for item in info["Config"].get("Env") or []:
        key, _, value = item.partition("=")
        out[key] = value
    return out


class Deployer:
    def __init__(self, base_url: str, write_token: str) -> None:
        # Writes wait for every replica to become healthy (60 s each, up to 4 replicas).
        self.http = httpx.AsyncClient(
            base_url=base_url, timeout=httpx.Timeout(10.0, connect=3.0, read=330.0)
        )
        self.write_token = write_token

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _get(self, path: str, **params) -> dict:
        r = await self.http.get(path, params=params, timeout=10.0)
        if r.status_code >= 400:
            raise UpstreamError(f"deployer GET {path}", r.status_code, r.text)
        return r.json()

    async def images(self, service: str) -> list[str]:
        return (await self._get("/images", service=service))["tags"]

    async def deploys(self, service: str) -> list[dict]:
        return (await self._get("/deploys", service=service))["changes"]

    async def migrations(self, service: str, frm: str, to: str) -> list[dict]:
        return (await self._get("/migrations", service=service, **{"from": frm, "to": to}))[
            "migrations"
        ]

    async def write(self, path: str, body: dict) -> tuple[int, dict]:
        """POST /deploy|/config|/scale. Returns (status, body); never raises on HTTP errors."""
        r = await self.http.post(path, json=body, headers={"X-Deployer-Token": self.write_token})
        try:
            data = r.json()
        except ValueError:
            data = {"text": r.text[:300]}
        return r.status_code, data


class Postgres:
    """Short-lived connections, one at a time per role."""

    def __init__(self, signal_url: str, flag_url: str) -> None:
        self.urls = {"signal": signal_url, "flag": flag_url}
        self.locks = {"signal": asyncio.Lock(), "flag": asyncio.Lock()}

    @asynccontextmanager
    async def connect(self, role: str):
        if not self.urls[role]:
            raise RuntimeError(f"no database URL configured for {role}")
        async with self.locks[role]:
            conn = await asyncpg.connect(
                self.urls[role],
                timeout=5,
                command_timeout=10,
                server_settings={"application_name": "executor", "statement_timeout": "5000"},
            )
            try:
                yield conn
            finally:
                await conn.close(timeout=5)
