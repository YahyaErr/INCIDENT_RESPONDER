"""Internal runtime-control endpoint (port 9001), token-protected.

Deliberately NOT part of the FastAPI app: it never passes through the middleware, so it
produces no metrics and no access logs, and it writes nothing to stdout/stderr.

  GET    /flags          {"active": {...}, "available": {name: default params}}
  POST   /flags          {"name": ..., "params": {...}}  -> set (params merged over defaults)
  DELETE /flags          clear all
  DELETE /flags/<name>   clear one
  GET|POST /admin/config  extra handlers a service registers with add_handler()

State lives in process memory only: a restart clears it.
"""

import asyncio
import hmac
import json
import os
import threading
from collections.abc import Callable, Coroutine
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PORT = int(os.environ.get("CONTROL_PORT", "9001"))
_TOKEN = os.environ.get("CONTROL_TOKEN", "")

Hook = Callable[[dict], Coroutine[Any, Any, None]]
Handler = Callable[[str, dict | None], tuple[int, Any]]

_available: dict[str, dict] = {}
_hooks: dict[str, Hook] = {}
_active: dict[str, dict] = {}
_handlers: dict[str, Handler] = {}
_loop: asyncio.AbstractEventLoop | None = None
_started = False


def register(name: str, defaults: dict | None = None, on_set: Hook | None = None) -> None:
    """Declare a flag this process supports. `on_set` runs on the event loop after the reply
    to the POST that set it."""
    _available[name] = dict(defaults or {})
    if on_set is not None:
        _hooks[name] = on_set


def add_handler(path: str, handler: Handler) -> None:
    """Serve `path` (GET and POST) on the control port. handler(method, body) -> (status, json)."""
    _handlers[path] = handler


def get(name: str) -> dict | None:
    """Params of an active flag (possibly {}), or None if inactive. Compare with `is None`."""
    return _active.get(name)


def _set(name: str, params: dict) -> dict:
    defaults = _available[name]
    merged = dict(defaults)
    for key, value in params.items():
        if key not in defaults:
            raise ValueError(f"unknown param {key!r}")
        kind = type(defaults[key])
        if kind is float and isinstance(value, int):
            value = float(value)
        if not isinstance(value, kind) or isinstance(value, bool) != (kind is bool):
            raise ValueError(f"param {key!r} must be {kind.__name__}")
        merged[key] = value
    _active[name] = merged
    return merged


def _run_hook(name: str, params: dict) -> None:
    """Runs after the HTTP reply is sent: a hook may make the process exit."""
    hook = _hooks.get(name)
    if hook is not None and _loop is not None:
        asyncio.run_coroutine_threadsafe(hook(params), _loop).result(timeout=10)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - silent by design
        pass

    def _reply(self, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorised(self) -> bool:
        given = self.headers.get("X-Control-Token", "")
        if hmac.compare_digest(given.encode(), _TOKEN.encode()):
            return True
        self._reply(401, {"error": "unauthorised"})
        return False

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}") if length else {}

    def do_GET(self) -> None:
        if not self._authorised():
            return
        if self.path == "/flags":
            self._reply(200, {"active": _active, "available": _available})
        elif self.path in _handlers:
            self._reply(*_handlers[self.path]("GET", None))
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._authorised():
            return
        try:
            body = self._body()
        except ValueError:
            self._reply(400, {"error": "invalid json"})
            return
        if self.path in _handlers:
            self._reply(*_handlers[self.path]("POST", body))
            return
        if self.path != "/flags":
            self._reply(404, {"error": "not found"})
            return
        name, params = body.get("name"), body.get("params") or {}
        if name not in _available:
            self._reply(400, {"error": f"unsupported: {name!r}", "available": list(_available)})
            return
        if not isinstance(params, dict):
            self._reply(400, {"error": "params must be an object"})
            return
        try:
            merged = _set(name, params)
        except ValueError as exc:
            self._reply(400, {"error": str(exc)})
            return
        self._reply(200, {"name": name, "params": merged})
        _run_hook(name, merged)

    def do_DELETE(self) -> None:
        if not self._authorised():
            return
        if self.path == "/flags":
            _active.clear()
            self._reply(200, {"active": _active})
        elif self.path.startswith("/flags/"):
            _active.pop(self.path.removeprefix("/flags/"), None)
            self._reply(200, {"active": _active})
        else:
            self._reply(404, {"error": "not found"})


class _QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # never print tracebacks for this endpoint


def start(loop: asyncio.AbstractEventLoop) -> None:
    """Start the control server in a daemon thread. Does nothing without CONTROL_TOKEN."""
    global _loop, _started
    _loop = loop
    if _started or not _TOKEN:
        return
    server = _QuietServer(("0.0.0.0", PORT), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _started = True
