"""Loki tools: search_logs, top_error_signatures, get_trace (through /loki/loki/api/v1/...)."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from agent.tools.base import Args, ToolContext, ToolError, clock_text, gateway_get
from agent.tools.summarize import matrix_lines, parse_record, record_text, signatures
from agent.tools.vocab import AppService

SIGNATURE_LINES = 300
SHOWN_SIGNATURES = 8


async def loki_range(
    ctx: ToolContext,
    logql: str,
    minutes: int,
    limit: int,
    direction: str = "backward",
    step: int | None = None,
) -> tuple[dict[str, Any], str]:
    """Log lines (limit) or, with step, a metric query (count_over_time, rate)."""
    end = ctx.now()
    start = end - minutes * 60
    params = {"query": logql, "start": str(int(start * 1e9)), "end": str(int(end * 1e9))}
    if step:
        params["step"] = str(step)
        query = f"LogQL {clock_text(start)}..{clock_text(end)} step {step}s: {logql}"
    else:
        params |= {"limit": str(limit), "direction": direction}
        query = f"LogQL {clock_text(start)}..{clock_text(end)} limit {limit}: {logql}"
    body = await gateway_get(ctx, "/loki/loki/api/v1/query_range", params, query)
    return body["data"], query


def stream_rows(data: dict[str, Any]) -> list[tuple[float, str, str]]:
    rows = []
    for stream in data.get("result", []):
        service = stream.get("stream", {}).get("service", "?")
        for t, line in stream.get("values", []):
            rows.append((int(t) / 1e9, service, line))
    return rows


def fit(lines: list[str], budget: int = 1300) -> list[str]:
    out, used = [], 0
    for i, line in enumerate(lines):
        if used + len(line) + 1 > budget:
            out.append(f"(+{len(lines) - i} more lines not shown)")
            break
        out.append(line)
        used += len(line) + 1
    return out


# --------------------------------------------------------------------------- search_logs ---


class SearchLogsArgs(Args):
    logql: str = Field(
        min_length=1,
        max_length=2000,
        description='A LogQL query, e.g. {service="orders", level="error"} |= "timeout".',
    )
    window_minutes: int = Field(default=15, ge=1, le=360)
    limit: int = Field(default=50, ge=1, le=200, description="Most lines to fetch.")


async def search_logs(ctx: ToolContext, a: SearchLogsArgs) -> tuple[str, str]:
    """Search logs with LogQL (labels: service, level; trace_id and route are structured metadata,
    filter with | trace_id="..."). Shows the newest lines first, each as level, message, error
    type/message with the failing code location, status, version and trace_id. A metric query
    (count_over_time, rate) is summarised per series."""
    data, query = await loki_range(ctx, a.logql, a.window_minutes, a.limit)
    if data.get("resultType") == "matrix":
        lines = matrix_lines(data.get("result", []))
        return "\n".join(lines or ["(no data)"]), query
    rows = sorted(stream_rows(data), reverse=True)
    if not rows:
        return "(no log lines)", query
    head = f"{len(rows)} lines, newest first" + (
        " (limit reached: narrow the query or the window)" if len(rows) >= a.limit else ""
    )
    lines = [
        f"{clock_text(t)} {svc} {record_text(parse_record(line), width=200)}"
        for t, svc, line in rows
    ]
    return "\n".join([head, *fit(lines)]), query


# ------------------------------------------------------------------- top_error_signatures ---


class ErrorSignaturesArgs(Args):
    service: AppService | None = Field(default=None, description="One service (default: all).")
    window_minutes: int = Field(default=30, ge=1, le=360)


async def top_error_signatures(ctx: ToolContext, a: ErrorSignaturesArgs) -> tuple[str, str]:
    """Error-level log lines: exact counts per service with when they started, then the newest
    lines grouped into signatures (service, exception type, message with numbers and ids
    replaced, failing code location) with versions that logged them, routes and one example
    trace_id. The fastest way to see what is failing and since when."""
    selector = f'service="{a.service}"' if a.service else 'service=~".+"'
    logql = f'{{{selector}, level="error"}}'
    counting = f"sum by (service) (count_over_time({logql}[1m]))"
    per_minute, count_query = await loki_range(ctx, counting, a.window_minutes, 0, step=60)
    data, query = await loki_range(ctx, logql, a.window_minutes, SIGNATURE_LINES)
    query = f"{count_query}; {query}"
    totals = []
    for series in per_minute.get("result", []):
        points = [(float(t), float(v)) for t, v in series.get("values", []) if float(v) > 0]
        if points:
            service = series.get("metric", {}).get("service", "?")
            totals.append((sum(v for _, v in points), service, points[0][0] - 60, points[-1][0]))
    rows = stream_rows(data)
    if not rows and not totals:
        return f"(no error lines in the last {a.window_minutes}m)", query
    totals.sort(reverse=True)
    lines = [
        f"error lines in the last {a.window_minutes}m: "
        + ", ".join(f"{svc} {int(n)} (from ~{clock_text(t1)})" for n, svc, t1, _ in totals)
    ]
    sigs = signatures(rows)
    lines.append(f"signatures in the newest {len(rows)} lines:")
    for s in sigs[:SHOWN_SIGNATURES]:
        where = f" @ {s.frame}" if s.frame else ""
        lines.append(
            f"{s.count}x {s.service} {s.type}: {s.message}{where} | seen {clock_text(s.first)}"
            f"..{clock_text(s.last)} | versions {','.join(sorted(s.versions)) or '?'} | "
            f"routes {','.join(sorted(s.routes))[:60] or '-'} | trace {s.example_trace or '-'}"
        )
    if len(sigs) > SHOWN_SIGNATURES:
        rest = sum(s.count for s in sigs[SHOWN_SIGNATURES:])
        lines.append(f"(+{len(sigs) - SHOWN_SIGNATURES} rarer signatures, {rest} lines)")
    return "\n".join(fit(lines, 1450)), query


# ----------------------------------------------------------------------------- get_trace ---


class TraceArgs(Args):
    trace_id: str = Field(pattern=r"^[0-9a-f]{16,32}$", description="A trace_id from a log line.")
    window_minutes: int = Field(default=60, ge=1, le=360)


async def get_trace(ctx: ToolContext, a: TraceArgs) -> tuple[str, str]:
    """Every log line of one request across services (the trace_id that X-Request-ID carries),
    in time order: which service called which, statuses, durations and the error where it
    failed."""
    logql = f'{{service=~".+"}} | trace_id="{a.trace_id}"'
    data, query = await loki_range(ctx, logql, a.window_minutes, 200, direction="forward")
    rows = sorted(stream_rows(data))
    if not rows:
        raise ToolError(
            f"no log lines with trace_id {a.trace_id} in the last {a.window_minutes}m", query
        )
    services = sorted({svc for _, svc, _ in rows})
    lines = [f"{len(rows)} lines across {', '.join(services)}"]
    lines += [
        f"{clock_text(t)} {svc} {record_text(parse_record(line), width=200)}"
        for t, svc, line in rows
    ]
    return "\n".join(fit(lines, 1450)), query


TOOLS = [
    ("search_logs", SearchLogsArgs, search_logs),
    ("top_error_signatures", ErrorSignaturesArgs, top_error_signatures),
    ("get_trace", TraceArgs, get_trace),
]
