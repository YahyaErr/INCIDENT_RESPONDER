"""One get_logger(). JSON lines, one object per record, built with the standard library only.

Fields: ts, level, service, version, logger, msg, trace_id, route, method, status, duration_ms,
error.{type,message,stack}. Absent values are omitted. Error-level records also increment
app_errors_total{service,type}.
"""

import json
import logging
import os
import traceback
from datetime import UTC, datetime

from common import metrics, tracing

_configured = False
_REQUEST_FIELDS = ("route", "method", "status", "duration_ms")


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, version: str) -> None:
        super().__init__()
        self.service = service
        self.version = version

    def format(self, record: logging.LogRecord) -> str:
        out: dict = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "service": self.service,
            "version": self.version,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        trace_id = tracing.trace_id_var.get()
        if trace_id:
            out["trace_id"] = trace_id
        route, method = tracing.current_route(), tracing.current_method()
        if route:
            out["route"] = route
        if method:
            out["method"] = method
        for field in _REQUEST_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                out[field] = value
        data = getattr(record, "data", None)
        if data is not None:
            out["data"] = data
        if record.exc_info and record.exc_info[0] is not None:
            etype, evalue, etb = record.exc_info
            out["error"] = {
                "type": etype.__name__,
                "message": str(evalue),
                "stack": "".join(traceback.format_exception(etype, evalue, etb)),
            }
        return json.dumps(out, default=str)


class ErrorCounter(logging.Handler):
    """Counts every error-level record in app_errors_total{type}."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)

    def emit(self, record: logging.LogRecord) -> None:
        etype = record.exc_info[0] if record.exc_info and record.exc_info[0] else None
        metrics.APP_ERRORS.labels(metrics.SERVICE, etype.__name__ if etype else "error").inc()


def _configure() -> None:
    global _configured
    if _configured:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(metrics.SERVICE, metrics.VERSION))
    root = logging.getLogger()
    root.handlers = [handler, ErrorCounter()]
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    # uvicorn installs its own text handlers before importing the app; route them through ours.
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    # Our middleware writes the one access line per request. uvicorn still calls its access
    # logger even with --no-access-log, so disable it outright.
    logging.getLogger("uvicorn.access").disabled = True
    # httpx logs every request at INFO; the client metrics and access lines already cover it.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    _configured = True


def get_logger(name: str) -> logging.Logger:
    _configure()
    return logging.getLogger(name)
