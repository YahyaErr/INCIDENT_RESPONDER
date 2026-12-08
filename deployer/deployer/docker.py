"""Minimal Docker Engine API client (through the socket proxy) and service recreation.

Only the calls the proxy allows are used; see docs/decisions/0003-deployer.md.
"""

import asyncio
import io
import json
import tarfile
from urllib.parse import quote

import httpx

PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
NUMBER_LABEL = "com.docker.compose.container-number"
# Overwritten on recreate so `docker compose up` sees the container as changed and recreates
# it from the compose definition (the baseline). Compose cannot match a container without it.
CONFIG_HASH_LABEL = "com.docker.compose.config-hash"


class DockerError(RuntimeError):
    pass


class Docker:
    def __init__(self, base_url: str, project: str) -> None:
        self.http = httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(30.0, connect=3.0))
        self.project = project

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _call(self, method: str, path: str, **kw) -> httpx.Response:
        r = await self.http.request(method, path, **kw)
        if r.status_code >= 400:
            raise DockerError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
        return r

    async def ping(self) -> None:
        await self._call("GET", "/_ping")

    async def containers(self, service: str) -> list[dict]:
        """Containers of a compose service (running or not), ordered by replica number."""
        filters = {"label": [f"{PROJECT_LABEL}={self.project}", f"{SERVICE_LABEL}={service}"]}
        r = await self._call(
            "GET", "/containers/json", params={"all": "1", "filters": json.dumps(filters)}
        )
        items = [c for c in r.json() if not c["Names"][0].endswith(("-next", "-prev"))]
        return sorted(items, key=lambda c: int(c["Labels"].get(NUMBER_LABEL, "1")))

    async def inspect(self, cid: str) -> dict:
        return (await self._call("GET", f"/containers/{cid}/json")).json()

    async def images(self, repo: str) -> list[dict]:
        """Local images whose reference matches repo (any tag)."""
        filters = {"reference": [repo]}
        r = await self._call("GET", "/images/json", params={"filters": json.dumps(filters)})
        return r.json()

    async def image(self, ref: str) -> dict | None:
        r = await self.http.get(f"/images/{quote(ref, safe='')}/json")
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise DockerError(f"GET image {ref} -> {r.status_code}: {r.text[:300]}")
        return r.json()

    async def create(self, name: str, body: dict) -> str:
        r = await self._call("POST", "/containers/create", params={"name": name}, json=body)
        return r.json()["Id"]

    async def start(self, cid: str) -> None:
        await self._call("POST", f"/containers/{cid}/start")

    async def stop(self, cid: str, timeout: int = 10) -> None:
        r = await self.http.post(f"/containers/{cid}/stop", params={"t": str(timeout)})
        if r.status_code not in (204, 304):
            raise DockerError(f"stop {cid} -> {r.status_code}: {r.text[:300]}")

    async def rename(self, cid: str, name: str) -> None:
        await self._call("POST", f"/containers/{cid}/rename", params={"name": name})

    async def remove(self, cid: str) -> None:
        await self._call("DELETE", f"/containers/{cid}", params={"force": "1"})

    async def read_dir(self, cid: str, path: str) -> dict[str, str]:
        """Text files under `path` in a (created) container, keyed by path relative to it."""
        r = await self.http.get(f"/containers/{cid}/archive", params={"path": path})
        if r.status_code == 404:
            return {}
        if r.status_code >= 400:
            raise DockerError(f"archive {path} -> {r.status_code}: {r.text[:300]}")
        out: dict[str, str] = {}
        with tarfile.open(fileobj=io.BytesIO(r.content)) as tar:
            for member in tar.getmembers():
                if member.isfile():
                    data = tar.extractfile(member)
                    rel = member.name.split("/", 1)[1] if "/" in member.name else member.name
                    out[rel] = data.read().decode() if data else ""
        return out

    async def wait_healthy(self, cid: str, timeout: float) -> str:
        """'healthy', or the last state seen ('unhealthy', 'starting', 'restarting', ...)."""
        deadline = asyncio.get_running_loop().time() + timeout
        status = "unknown"
        while asyncio.get_running_loop().time() < deadline:
            state = (await self.inspect(cid))["State"]
            health = (state.get("Health") or {}).get("Status")
            status = health or state["Status"]
            if status == "healthy" or (health is None and state["Status"] == "running"):
                return "healthy"
            await asyncio.sleep(1)
        info = await self.inspect(cid)
        if info["State"]["Restarting"] or info.get("RestartCount", 0) > 0:
            return "restarting"
        return status


def compose_env(container: dict, image: dict | None) -> dict[str, str]:
    """Environment set by compose/deploys: the container env minus what the image defines."""
    image_env = set((image or {}).get("Config", {}).get("Env") or [])
    env = {}
    for item in container["Config"].get("Env") or []:
        if item in image_env:
            continue
        key, _, value = item.partition("=")
        env[key] = value
    return env


def create_body(
    old: dict, image_ref: str, image_id: str, env: dict[str, str], name: str, number: int
) -> dict:
    """Create-request body for a replacement (or extra replica) of `old`."""
    cfg = old["Config"]
    labels = dict(cfg.get("Labels") or {})
    labels[CONFIG_HASH_LABEL] = "deployer"
    labels["com.docker.compose.image"] = image_id
    labels[NUMBER_LABEL] = str(number)
    service = labels.get(SERVICE_LABEL, "")
    endpoints = {}
    for net in old["NetworkSettings"].get("Networks") or {}:
        endpoints[net] = {"Aliases": sorted({service, name})}
    body = {
        "Image": image_ref,
        "Env": [f"{k}={v}" for k, v in env.items()],
        "Labels": labels,
        "HostConfig": old["HostConfig"],
        "NetworkingConfig": {"EndpointsConfig": endpoints},
    }
    if cfg.get("Healthcheck"):
        body["Healthcheck"] = cfg["Healthcheck"]
    return body
