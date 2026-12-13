"""Record tool fixtures from the live stack, or re-render them offline.

    make record-tool-fixtures name=<fixture>     (runs this in a one-off container from the
                                                 responder image, on the responder network)
    uv run --package agent python agent/tests/record_fixtures.py rerender <fixture.json.gz>

record: calls every tool once (the clock frozen at the start) through a transport that keeps
each request and response, and writes JSON to stdout: the frozen clock, t0, the calls with the
content each produced, and the HTTP exchanges (the Make target gzips it: error lines carry
stack traces). The tests replay the exchanges through
httpx.MockTransport and expect the same content. rerender: replays a fixture and rewrites the
expected content (after an intentional change to a summary format), without the live stack.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from agent.tools import ToolContext, tools_for

INCIDENT_ID = "inc-fixture-01"
SESSIONS = 'sum by (application_name) (pg_stat_activity_count{backend_type="client backend"})'
ORDERS_ERRORS = '{service="orders", level="error"}'
ORDER = [
    ("get_active_alerts", {}),
    ("what_changed", {"window_minutes": 60}),
    ("service_catalog", {}),
    ("service_catalog", {"service": "orders"}),
    ("read_runbook", {"name": "index"}),
    ("compare_windows", {"signal": "error_ratio"}),
    ("compare_windows", {"signal": "db_sessions"}),
    (
        "query_metrics",
        {
            "promql": SESSIONS,
            "window_minutes": 30,
        },
    ),
    ("query_metrics", {"promql": "service:http_error_ratio:rate1m", "window_minutes": 0}),
    ("top_error_signatures", {"window_minutes": 10}),
    (
        "search_logs",
        {"logql": ORDERS_ERRORS, "window_minutes": 10, "limit": 20},
    ),
    ("get_trace", None),  # trace_id taken from the signatures above
    ("resource_usage", {"service": "orders"}),
    ("container_status", {}),
    ("db_sessions", {}),
    ("db_session_detail", {"application_name": "orders"}),
    ("db_locks", {}),
    ("db_long_transactions", {"min_seconds": 30}),
    ("queue_status", {}),
    ("cache_status", {}),
    (
        "check_action",
        {"action": "rollback", "params_json": '{"service": "orders", "tag": "1.0.0"}'},
    ),
    ("check_action", {"action": "restart", "params_json": '{"service": "postgres"}'}),
]
TRACE = re.compile(r"trace ([0-9a-f]{32})")


def _key(method: str, host: str, path: str, params: list, body: Any) -> str:
    return json.dumps([method, host, path, sorted(params), body], sort_keys=True)


def _body(content: bytes) -> Any:
    if not content:
        return None
    try:
        return json.loads(content)
    except ValueError:
        return content.decode(errors="replace")


class Recording(httpx.AsyncBaseTransport):
    def __init__(self, host: str, inner: httpx.AsyncBaseTransport, out: list[dict]):
        self.host, self.inner, self.out = host, inner, out

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.inner.handle_async_request(request)
        raw = b"".join([chunk async for chunk in response.aiter_raw()])
        await response.aclose()
        headers = {
            k: v
            for k, v in response.headers.items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        }
        decoded = httpx.Response(response.status_code, headers=response.headers, content=raw)
        content = decoded.content
        self.out.append(
            {
                "host": self.host,
                "method": request.method,
                "path": request.url.path,
                "params": list(request.url.params.multi_items()),
                "request": _body(request.content),
                "status": response.status_code,
                "body": _body(content),
            }
        )
        return httpx.Response(response.status_code, headers=headers, content=content)


class Replay(httpx.AsyncBaseTransport):
    def __init__(self, host: str, exchanges: list[dict]):
        self.host = host
        self.by_key = {
            _key(e["method"], e["host"], e["path"], e["params"], e["request"]): e
            for e in exchanges
            if e["host"] == host
        }

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        key = _key(
            request.method,
            self.host,
            request.url.path,
            [list(p) for p in request.url.params.multi_items()],
            _body(request.content),
        )
        found = self.by_key.get(key)
        if found is None:
            raise AssertionError(f"no recorded exchange for {key}")
        body = found["body"]
        if isinstance(body, str):
            return httpx.Response(found["status"], text=body)
        return httpx.Response(found["status"], json=body)


def context(
    fixture: dict,
    gateway: httpx.AsyncBaseTransport,
    executor: httpx.AsyncBaseTransport,
    catalog: Path,
) -> ToolContext:
    return ToolContext(
        fixture["incident_id"],
        httpx.AsyncClient(base_url="http://read-gateway:8080", transport=gateway, timeout=30),
        httpx.AsyncClient(base_url="http://executor:8092", transport=executor, timeout=60),
        catalog,
        responder_id="agent-staged",
        t0=fixture["t0"],
        clock=lambda: fixture["now"],
    )


async def run_calls(ctx: ToolContext, calls: list[tuple[str, dict | None]]) -> list[dict]:
    tools = {t.name: t for t in tools_for("single", ctx)}
    done: list[dict] = []
    for i, (name, args) in enumerate(calls):
        if args is None:  # get_trace: the first example trace among the signatures
            found = next((m for c in done for m in TRACE.findall(c["content"])), None)
            if not found:
                continue
            args = {"trace_id": found}
        call = {"type": "tool_call", "id": f"call-{i}", "name": name, "args": args}
        message = await tools[name].ainvoke(call)
        done.append(
            {"tool": name, "args": args, "content": message.content, "artifact": message.artifact}
        )
    return done


async def record() -> dict:
    now = time.time()
    t0 = float(os.environ.get("FIXTURE_T0") or now - 900)
    exchanges: list[dict] = []
    fixture = {"incident_id": INCIDENT_ID, "now": now, "t0": t0}
    ctx = context(
        fixture,
        Recording("gateway", httpx.AsyncHTTPTransport(), exchanges),
        Recording("executor", httpx.AsyncHTTPTransport(), exchanges),
        Path(os.environ.get("CATALOG_DIR", "/catalog")),
    )
    ctx.gateway.base_url = os.environ.get("READ_GATEWAY_URL", "http://read-gateway:8080")
    ctx.executor.base_url = os.environ.get("EXECUTOR_URL", "http://executor:8092")
    calls = await run_calls(ctx, ORDER)
    return {**fixture, "calls": calls, "exchanges": exchanges}


async def replay(fixture: dict, catalog: Path) -> list[dict]:
    ctx = context(
        fixture,
        Replay("gateway", fixture["exchanges"]),
        Replay("executor", fixture["exchanges"]),
        catalog,
    )
    return await run_calls(ctx, [(c["tool"], c["args"]) for c in fixture["calls"]])


def load(path: Path) -> dict:
    return json.loads(gzip.decompress(path.read_bytes()))


def main(argv: list[str]) -> int:
    if len(argv) == 1:
        json.dump(asyncio.run(record()), sys.stdout, indent=1, sort_keys=True)
        print()
        return 0
    if len(argv) == 3 and argv[1] == "rerender":
        path = Path(argv[2])
        fixture = load(path)
        catalog = Path(__file__).resolve().parents[2] / "catalog"
        fixture["calls"] = asyncio.run(replay(fixture, catalog))
        text = json.dumps(fixture, indent=1, sort_keys=True) + "\n"
        path.write_bytes(gzip.compress(text.encode(), 9, mtime=0))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
