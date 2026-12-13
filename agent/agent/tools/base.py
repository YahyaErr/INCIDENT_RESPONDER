"""Plumbing shared by the read tools: context, results, redaction, evidence ids.

Every tool returns (content, artifact) (LangChain response_format="content_and_artifact"):
  content   what the model reads: one block wrapped in <tool_output ...>, redacted, the summary
            capped at MAX_SUMMARY characters, the exact query on its own line
  artifact  {"tool", "args", "ok", "evidence_id", "query", "summary"} for the event store
Failures (bad query, gateway 4xx/5xx, timeouts, refused dry runs are NOT failures) come back as
results with ok=False and no evidence id; a tool never raises into the graph.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel, ConfigDict, ValidationError

MAX_SUMMARY = 1500
EVIDENCE = re.compile(r"^E(\d+)$")


def _drop_additional_properties(schema: dict[str, Any]) -> None:
    schema.pop("additionalProperties", None)


class Args(BaseModel):
    """Tool arguments: unknown keys are refused when validating; the schema sent to the model
    leaves `additionalProperties` out (Gemini does not support it)."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=_drop_additional_properties)


class ToolError(Exception):
    """A failure the model sees as a result."""

    def __init__(self, message: str, query: str = ""):
        super().__init__(message)
        self.query = query


@dataclass
class ToolContext:
    """What a stage's tools share. One per stage run; evidence ids continue across stages."""

    incident_id: str
    gateway: httpx.AsyncClient  # base_url = READ_GATEWAY_URL
    executor: httpx.AsyncClient  # base_url = EXECUTOR_URL
    catalog_dir: Path
    responder_id: str = "agent"
    t0: float | None = None  # incident start (epoch seconds); baselines end before it
    clock: Callable[[], float] = time.time
    next_evidence: int = 1
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)  # new in this context
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def seed(self, known: dict[str, Any] | None) -> ToolContext:
        """Continue numbering after the evidence ids already in the state."""
        numbers = [int(m[1]) for k in (known or {}) if (m := EVIDENCE.match(k))]
        self.next_evidence = max([self.next_evidence - 1, *numbers]) + 1
        return self

    def assign(self, record: dict[str, Any]) -> str:
        with self._lock:
            eid = f"E{self.next_evidence}"
            self.next_evidence += 1
            self.evidence[eid] = record
        return eid

    def now(self) -> float:
        return float(self.clock())


@dataclass
class Result:
    tool: str
    args: dict[str, Any]
    ok: bool
    summary: str
    query: str = ""
    evidence_id: str | None = None

    def content(self) -> str:
        eid = self.evidence_id or "none"
        lines = [f"evidence: {eid}"] if self.ok else []
        if self.query:
            lines.append(f"query: {self.query}")
        lines.append(self.summary)
        body = "\n".join(lines).replace("</tool_output", "</tool-output")
        return f'<tool_output tool="{self.tool}" evidence="{eid}">\n{body}\n</tool_output>'

    def artifact(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "args": self.args,
            "ok": self.ok,
            "evidence_id": self.evidence_id,
            "query": self.query,
            "summary": self.summary,
        }


# ------------------------------------------------------------------------------ redaction ---

_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)", re.S
        ),
        "[redacted-private-key]",
    ),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), "[redacted-jwt]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]+=*"), "Bearer [redacted]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "[redacted-key]"),
    (re.compile(r"\bAQ\.[0-9A-Za-z_-]{20,}"), "[redacted-key]"),
    (re.compile(r"\b([a-z][a-z0-9+.-]*://[^/\s:@\"']+):[^@\s/\"']+@"), r"\1:[redacted]@"),
    (
        re.compile(
            r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?key|token|authorization)"
            r"(\"?\s*[=:]\s*\"?)(?!\[redacted)[^\s\"',;&}]+"
        ),
        r"\1\2[redacted]",
    ),
    (re.compile(r"\b[\w.+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"), "[redacted-email]"),
    # hashes and opaque blobs (trace ids are 32 hex characters and stay)
    (re.compile(r"\b[0-9a-fA-F]{40,}\b"), "[redacted-hex]"),
    (
        re.compile(
            r"(?<![\w/+])(?=[A-Za-z0-9+/_-]*[0-9])(?=[A-Za-z0-9+/_-]*[A-Z])"
            r"(?=[A-Za-z0-9+/_-]*[a-z])[A-Za-z0-9+/_-]{40,}={0,2}"
        ),
        "[redacted-blob]",
    ),
]


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


def cap(text: str, limit: int = MAX_SUMMARY) -> str:
    if len(text) <= limit:
        return text
    note = "\n(... cut: narrow the query)"
    cut = text[: limit - len(note)]
    if "\n" in cut[-200:]:
        cut = cut[: cut.rfind("\n")]
    return cut + note


# ---------------------------------------------------------------------------- formatting ---


def clock_text(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), UTC).strftime("%H:%M:%SZ")


def ago(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 120:
        return f"{s}s"
    if s < 7200:
        return f"{s // 60}m"
    if s < 172800:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d"


def num(x: float | None) -> str:
    if x is None:
        return "-"
    if x != x:  # NaN: 0/0, e.g. an error ratio with no traffic
        return "NaN"
    if x in (float("inf"), float("-inf")):
        return str(x)
    if x == 0:
        return "0"
    if abs(x) >= 1e9 or abs(x) < 1e-3:
        return f"{x:.3g}"
    if abs(x) >= 1000:
        return f"{x:.0f}"
    return f"{x:.4g}"


def labels_text(metric: dict[str, str], drop: tuple[str, ...] = ("instance", "job")) -> str:
    name = metric.get("__name__", "")
    rest = {k: v for k, v in metric.items() if k != "__name__" and k not in drop}
    if not rest and not name:
        rest = {k: v for k, v in metric.items() if k != "__name__"}
    inner = ",".join(f'{k}="{v}"' for k, v in sorted(rest.items()))
    return f"{name}{{{inner}}}" if inner or not name else name


# ------------------------------------------------------------------------- HTTP helpers ---


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text.strip()[:300]
    if isinstance(body, dict):
        return str(body.get("error") or body.get("detail") or body.get("reason") or body)[:300]
    return str(body)[:300]


async def gateway_get(ctx: ToolContext, path: str, params: dict[str, Any], query: str) -> Any:
    try:
        response = await ctx.gateway.get(path, params=params)
    except httpx.TimeoutException as exc:
        raise ToolError("the read gateway timed out (narrow the window or query)", query) from exc
    except httpx.HTTPError as exc:
        raise ToolError(f"read gateway unreachable ({type(exc).__name__})", query) from exc
    if response.status_code != 200:
        raise ToolError(f"HTTP {response.status_code}: {_detail(response)}", query)
    try:
        return response.json()
    except ValueError as exc:
        raise ToolError("the read gateway returned something that is not JSON", query) from exc


# ---------------------------------------------------------------------------- definition ---

Impl = Callable[[ToolContext, Any], Awaitable[tuple[str, str]]]


async def execute(ctx: ToolContext, name: str, args: BaseModel, impl: Impl) -> tuple[str, dict]:
    """Run one tool body: assign an evidence id on success, turn any failure into a result."""
    shown = args.model_dump(mode="json")
    try:
        summary, query = await impl(ctx, args)
        summary, query = cap(redact(summary)), redact(query)
        result = Result(name, shown, True, summary, query)
        result.evidence_id = ctx.assign(
            {"tool": name, "args": shown, "query": query, "summary": summary}
        )
    except ToolError as exc:
        result = Result(name, shown, False, cap(redact(f"error: {exc}")), redact(exc.query))
    except Exception as exc:  # noqa: BLE001 - the model sees the failure, the graph goes on
        result = Result(name, shown, False, cap(redact(f"error: {type(exc).__name__}: {exc}")))
    return result.content(), result.artifact()


def _validation_message(name: str) -> Callable[[ValidationError], str]:
    def handle(exc: ValidationError) -> str:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e.get('loc', ())) or 'args'}: {e.get('msg')}"
            for e in exc.errors()[:5]
        )
        result = Result(name, {}, False, cap(redact(f"error: invalid arguments: {problems}")))
        return result.content()

    return handle


def define(ctx: ToolContext, name: str, schema: type[BaseModel], impl: Impl) -> BaseTool:
    """A LangChain tool (@tool, pydantic args schema) bound to this context.

    The description is the impl's docstring; arguments are validated by `schema` before the impl
    runs, and invalid arguments come back to the model as a result (no evidence id).
    """

    async def run(**kwargs: Any) -> tuple[str, dict]:
        return await execute(ctx, name, schema(**kwargs), impl)

    description = " ".join((impl.__doc__ or name).split())
    made = tool(
        name, description=description, args_schema=schema, response_format="content_and_artifact"
    )(run)
    made.handle_validation_error = _validation_message(name)
    return made
