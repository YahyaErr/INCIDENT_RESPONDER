"""Prometheus tools: query_metrics, compare_windows, resource_usage, container_status,
queue_status, cache_status. All reads go through the read gateway (/prom/api/v1/...)."""

from __future__ import annotations

import asyncio
import math
from typing import Any, Literal

from pydantic import Field, model_validator

from agent.tools.base import (
    Args,
    ToolContext,
    ToolError,
    ago,
    clock_text,
    gateway_get,
    labels_text,
    num,
)
from agent.tools.summarize import prom_lines, series_stats, stats_text
from agent.tools.vocab import COMPONENTS, AppService, Component

MAX_POINTS = 120
BASELINE_GAP_S = 300  # the baseline window ends this long before t0
DEFAULT_LOOKBACK_S = 3600  # baseline end when t0 is unknown


def _step(minutes: int) -> int:
    return max(15, (minutes * 60) // MAX_POINTS)


async def prom_instant(ctx: ToolContext, promql: str, at: float | None = None) -> dict[str, Any]:
    at = ctx.now() if at is None else at
    query = f"PromQL instant at {clock_text(at)}: {promql}"
    body = await gateway_get(
        ctx, "/prom/api/v1/query", {"query": promql, "time": f"{at:.3f}"}, query
    )
    return body["data"]


async def prom_range(ctx: ToolContext, promql: str, minutes: int) -> tuple[dict[str, Any], str]:
    end = ctx.now()
    start, step = end - minutes * 60, _step(minutes)
    query = f"PromQL range {clock_text(start)}..{clock_text(end)} step {step}s: {promql}"
    params = {"query": promql, "start": f"{start:.3f}", "end": f"{end:.3f}", "step": str(step)}
    body = await gateway_get(ctx, "/prom/api/v1/query_range", params, query)
    return body["data"], query


def _scalar_by(data: dict[str, Any], label: str) -> dict[str, float]:
    out = {}
    for series in data.get("result", []):
        try:
            out[series["metric"].get(label, "")] = float(series["value"][1])
        except (KeyError, IndexError, ValueError):
            continue
    return out


# ------------------------------------------------------------------------- query_metrics ---


class QueryMetricsArgs(Args):
    promql: str = Field(min_length=1, max_length=2000, description="A PromQL expression.")
    window_minutes: int = Field(
        default=30,
        ge=0,
        le=360,
        description="0 = instant value now; otherwise a range over the last N minutes.",
    )


async def query_metrics(ctx: ToolContext, a: QueryMetricsArgs) -> tuple[str, str]:
    """Run a PromQL query (metric names: docs/metrics.md, e.g. service:http_error_ratio:rate1m,
    service:http_latency_p95:1m, db_pool_in_use, container_memory_rss). window_minutes=0 gives
    the instant value; otherwise each series is summarised (last/min/max/mean, trend, the time a
    level shift happened). Use labels to narrow results; at most 10 series are shown."""
    if a.window_minutes == 0:
        data = await prom_instant(ctx, a.promql)
        query = f"PromQL instant at {clock_text(ctx.now())}: {a.promql}"
    else:
        data, query = await prom_range(ctx, a.promql, a.window_minutes)
    return "\n".join(prom_lines(data)), query


# ----------------------------------------------------------------------- compare_windows ---

Signal = Literal[
    "error_ratio",
    "latency_p95",
    "request_rate",
    "app_errors",
    "dependency_error_ratio",
    "memory_rss",
    "cpu",
    "db_pool_in_use",
    "db_pool_waiting",
    "event_loop_lag",
    "db_sessions",
]

SIGNALS: dict[str, str] = {
    "error_ratio": 'service:http_error_ratio:rate1m{service=~"$S"}',
    "latency_p95": 'service:http_latency_p95:1m{service=~"$S"}',
    "request_rate": 'service:http_requests:rate1m{service=~"$S"}',
    "app_errors": 'sum by (service, type) (rate(app_errors_total{service=~"$S"}[1m]))',
    "dependency_error_ratio": (
        'sum by (service, target) (rate(http_client_requests_total{service=~"$S",'
        'status=~"5..|timeout|error"}[1m])) / sum by (service, target) '
        '(rate(http_client_requests_total{service=~"$S"}[1m]))'
    ),
    "memory_rss": 'container_memory_rss{service=~"$S"}',
    "cpu": 'rate(container_cpu_usage_seconds_total{service=~"$S"}[1m])',
    "db_pool_in_use": 'db_pool_in_use{service=~"$S"}',
    "db_pool_waiting": 'db_pool_waiting{service=~"$S"}',
    "event_loop_lag": 'event_loop_lag_seconds{service=~"$S"}',
    "db_sessions": (
        'sum by (application_name) (pg_stat_activity_count{backend_type="client backend"})'
    ),
}
ALL_APPS = "gateway|orders|inventory|payments|notifier|mock-provider"


class CompareWindowsArgs(Args):
    signal: Signal | None = Field(
        default=None, description="A named signal; give this or promql, not both."
    )
    service: Component | None = Field(
        default=None, description="Limit a named signal to one service (default: all)."
    )
    promql: str | None = Field(
        default=None, max_length=2000, description="Any PromQL expression instead of a signal."
    )
    window_minutes: int = Field(default=10, ge=2, le=60, description="Length of both windows.")

    @model_validator(mode="after")
    def _one(self):
        if (self.signal is None) == (self.promql is None):
            raise ValueError("give exactly one of signal or promql")
        if self.service and self.promql:
            raise ValueError("service only applies to a named signal")
        return self


async def compare_windows(ctx: ToolContext, a: CompareWindowsArgs) -> tuple[str, str]:
    """Compare a signal now with before the incident: the average over the last N minutes
    against the average over N minutes ending 5 minutes before the incident started. Named
    signals: error_ratio, latency_p95, request_rate, app_errors, dependency_error_ratio,
    memory_rss, cpu, db_pool_in_use, db_pool_waiting, event_loop_lag, db_sessions; or any PromQL.
    Series are sorted by the size of the change."""
    if a.signal:
        expr = SIGNALS[a.signal].replace("$S", a.service or ALL_APPS)
    else:
        expr = a.promql or ""
    now = ctx.now()
    base_end = ctx.t0 - BASELINE_GAP_S if ctx.t0 else now - DEFAULT_LOOKBACK_S
    w = a.window_minutes
    sub = f"avg_over_time(({expr})[{w}m:30s])"
    query = f"{sub} at {clock_text(base_end)} (baseline) and {clock_text(now)} (now)"
    before, after = await asyncio.gather(
        prom_instant(ctx, sub, base_end), prom_instant(ctx, sub, now)
    )
    for data in (before, after):
        if data.get("resultType") != "vector":
            raise ToolError("compare_windows needs an expression that returns a vector", query)

    def keyed(data: dict[str, Any]) -> dict[str, float | None]:
        out: dict[str, float | None] = {}
        for series in data["result"]:
            value = float(series["value"][1])
            out[labels_text(series["metric"])] = value if math.isfinite(value) else None
        return out

    b, n = keyed(before), keyed(after)
    rows = []
    for key in sorted(set(b) | set(n)):
        old, new = b.get(key), n.get(key)
        if old is None and new is None:
            rows.append((-1.0, f"{key or '{}'}: baseline=NaN now=NaN (no data in either window)"))
        elif old is None:
            rows.append((float("inf"), f"{key or '{}'}: baseline=no data now={num(new)}"))
        elif new is None:
            rows.append((float("inf"), f"{key or '{}'}: baseline={num(old)} now=no data"))
        else:
            change = (new - old) / abs(old) * 100 if old else (0.0 if new == 0 else float("inf"))
            pct = "n/a" if change == float("inf") else f"{change:+.0f}%"
            rows.append((abs(change), f"{key or '{}'}: baseline={num(old)} now={num(new)} {pct}"))
    rows.sort(key=lambda r: -r[0])
    head = (
        f"baseline {clock_text(base_end - w * 60)}..{clock_text(base_end)} vs now "
        f"{clock_text(now - w * 60)}..{clock_text(now)}"
        + ("" if ctx.t0 else " (incident start unknown: baseline = an hour ago)")
    )
    lines = [head, *(text for _, text in rows[:15])] if rows else [head, "(no data)"]
    if len(rows) > 15:
        lines.append(f"(+{len(rows) - 15} more series)")
    return "\n".join(lines), query


# ------------------------------------------------------------------------ resource_usage ---


class ServiceArgs(Args):
    service: Component


RESOURCE_QUERIES: list[tuple[str, str, bool]] = [
    # (label, PromQL with $S, apps only)
    ("memory_rss_bytes", 'container_memory_rss{service="$S"}', False),
    ("cpu_cores", 'rate(container_cpu_usage_seconds_total{service="$S"}[1m])', False),
    ("event_loop_lag_s", 'event_loop_lag_seconds{service="$S"}', True),
    ("db_pool_in_use", 'db_pool_in_use{service="$S"}', True),
    ("db_pool_waiting", 'db_pool_waiting{service="$S"}', True),
    ("open_fds", 'process_open_fds{job="services",service="$S"}', True),
]


async def resource_usage(ctx: ToolContext, a: ServiceArgs) -> tuple[str, str]:
    """Resource use of one service over the last 30 minutes: memory (RSS against the container
    limit), CPU, OOM kills, and for app services event-loop lag, DB pool in use/waiting and
    open file descriptors."""
    app = a.service not in ("postgres", "redis")
    picked = [
        (label, q.replace("$S", a.service))
        for label, q, only in RESOURCE_QUERIES
        if app or not only
    ]
    limit_q = f'container_spec_memory_limit_bytes{{service="{a.service}"}}'
    oom_q = f'increase(container_oom_events_total{{service="{a.service}"}}[30m])'
    pool_q = f'db_pool_max{{service="{a.service}"}}'
    ranges = await asyncio.gather(*(prom_range(ctx, q, 30) for _, q in picked))
    limit, oom, pool = await asyncio.gather(
        prom_instant(ctx, limit_q), prom_instant(ctx, oom_q), prom_instant(ctx, pool_q)
    )
    lines = [f"{a.service}, last 30 minutes"]
    for (label, _), (data, _) in zip(picked, ranges, strict=True):
        found = data.get("result", [])
        if not found:
            continue
        for series in found[:3]:
            s = series_stats([(float(t), float(v)) for t, v in series["values"]])
            if s:
                lines.append(f"{label}: {stats_text(s)}")
    lim = next(iter(_scalar_by(limit, "service").values()), 0.0)
    if lim:
        rss = next((ln for ln in lines if ln.startswith("memory_rss_bytes")), None)
        lines.append(f"memory_limit_bytes: {num(lim)}" + ("" if rss else " (no RSS data)"))
    else:
        lines.append("memory_limit_bytes: none")
    ooms = sum(_scalar_by(oom, "service").values())
    lines.append(f"oom_kills_30m: {num(ooms)}")
    pmax = _scalar_by(pool, "service")
    if pmax:
        lines.append(f"db_pool_max: {num(next(iter(pmax.values())))}")
    if len(lines) == 1:
        lines.append("(no data for this service)")
    query = "PromQL range 30m: " + "; ".join(q for _, q in picked) + f"; instant: {limit_q}; "
    query += f"{oom_q}; {pool_q}"
    return "\n".join(lines), query


# ---------------------------------------------------------------------- container_status ---


class OptionalServiceArgs(Args):
    service: Component | None = Field(default=None, description="One service (default: all).")


STATUS_QUERIES = {
    "up": 'up{job="services"}',
    "version": "build_info",
    "started": 'process_start_time_seconds{job="services"}',
    "restarts": 'changes(process_start_time_seconds{job="services"}[30m])',
    "oom": "increase(container_oom_events_total[30m])",
    "seen": "time() - container_last_seen",
    "pg_up": "pg_up",
    "redis_up": "redis_up",
}


async def container_status(ctx: ToolContext, a: OptionalServiceArgs) -> tuple[str, str]:
    """Is each service up, which version runs, when its process started, restarts and OOM kills
    in the last 30 minutes, and whether its container is running (cAdvisor last seen). postgres
    and redis report pg_up / redis_up."""
    keys = list(STATUS_QUERIES)
    results = await asyncio.gather(*(prom_instant(ctx, STATUS_QUERIES[k]) for k in keys))
    data = dict(zip(keys, results, strict=True))
    now = ctx.now()
    versions: dict[str, str] = {}
    for series in data["version"].get("result", []):
        versions[series["metric"].get("service", "")] = series["metric"].get("version", "?")
    up, started = _scalar_by(data["up"], "service"), _scalar_by(data["started"], "service")
    restarts, oom = _scalar_by(data["restarts"], "service"), _scalar_by(data["oom"], "service")
    seen = _scalar_by(data["seen"], "service")
    pg_up = next(iter(_scalar_by(data["pg_up"], "instance").values()), None)
    redis_up = next(iter(_scalar_by(data["redis_up"], "instance").values()), None)
    wanted = [a.service] if a.service else list(COMPONENTS)
    lines = []
    for svc in wanted:
        parts = [svc]
        if svc == "postgres":
            parts.append(f"pg_up={num(pg_up)}")
        elif svc == "redis":
            parts.append(f"redis_up={num(redis_up)}")
        else:
            parts.append(f"up={num(up.get(svc))}")
            parts.append(f"version={versions.get(svc, '?')}")
            if svc in started:
                parts.append(f"started={clock_text(started[svc])} ({ago(now - started[svc])} ago)")
            parts.append(f"restarts_30m={num(restarts.get(svc, 0.0))}")
        parts.append(f"oom_30m={num(oom.get(svc, 0.0))}")
        if svc in seen:
            parts.append(
                "container=running" if seen[svc] < 60 else f"container=gone {ago(seen[svc])}"
            )
        else:
            parts.append("container=not seen")
        lines.append(" ".join(parts))
    query = "PromQL instant: " + "; ".join(STATUS_QUERIES.values())
    return "\n".join(lines), query


# -------------------------------------------------------------------- queue / cache status ---


class NoArgs(Args):
    """No arguments."""


QUEUE_RANGE = {
    "queued (redis notifications)": 'redis_key_size{key="notifications"}',
    "in progress (notifications:processing)": 'redis_key_size{key="notifications:processing"}',
    "jobs/s by status": 'sum by (status) (rate(jobs_processed_total{service="notifier"}[1m]))',
}
QUEUE_INSTANT = {
    "seconds since last job": 'time() - last_job_processed_timestamp_seconds{service="notifier"}',
    "notifier up": 'up{service="notifier"}',
    "notifier restarts 30m": 'changes(process_start_time_seconds{service="notifier"}[30m])',
}


async def _range_and_instant(
    ctx: ToolContext, ranged: dict[str, str], instant: dict[str, str]
) -> tuple[list[str], str]:
    rs = await asyncio.gather(*(prom_range(ctx, q, 30) for q in ranged.values()))
    ins = await asyncio.gather(*(prom_instant(ctx, q) for q in instant.values()))
    lines = []
    for label, (data, _) in zip(ranged, rs, strict=True):
        found = data.get("result", [])
        if not found:
            lines.append(f"{label}: (no data)")
        for series in found[:4]:
            s = series_stats([(float(t), float(v)) for t, v in series["values"]])
            extra = labels_text(series["metric"], drop=("instance", "job", "service", "db", "key"))
            if s:
                tag = f" {extra}" if extra and extra != "{}" else ""
                lines.append(f"{label}{tag}: {stats_text(s)}")
    for label, data in zip(instant, ins, strict=True):
        values = [float(s["value"][1]) for s in data.get("result", [])]
        lines.append(f"{label}: {num(values[0]) if values else '(no data)'}")
    query = "PromQL range 30m: " + "; ".join(ranged.values()) + "; instant: "
    return lines, query + "; ".join(instant.values())


async def queue_status(ctx: ToolContext, a: NoArgs) -> tuple[str, str]:
    """The notification queue over the last 30 minutes: jobs waiting in Redis, jobs taken but not
    finished, processing rate by status, time since the last processed job, and whether the
    notifier is up or restarting."""
    lines, query = await _range_and_instant(ctx, QUEUE_RANGE, QUEUE_INSTANT)
    return "\n".join(["notification queue, last 30 minutes", *lines]), query


CACHE_RANGE = {
    "lookups/s by result": "sum by (result) (rate(cache_requests_total[1m]))",
    "hit ratio": 'sum(rate(cache_requests_total{result="hit"}[1m])) / '
    "sum(rate(cache_requests_total[1m]))",
    "redis memory bytes": "redis_memory_used_bytes",
}
CACHE_INSTANT = {
    "redis up": "redis_up",
    "redis clients": "redis_connected_clients",
    "cache error ratio 5m": 'sum(rate(cache_requests_total{result="error"}[5m])) / '
    "sum(rate(cache_requests_total[5m]))",
}


async def cache_status(ctx: ToolContext, a: NoArgs) -> tuple[str, str]:
    """The stock cache (inventory -> Redis) over the last 30 minutes: lookups by result
    (hit/miss/error), hit ratio, cache error ratio, and Redis up, memory and clients."""
    lines, query = await _range_and_instant(ctx, CACHE_RANGE, CACHE_INSTANT)
    return "\n".join(["stock cache and redis, last 30 minutes", *lines]), query


TOOLS = [
    ("query_metrics", QueryMetricsArgs, query_metrics),
    ("compare_windows", CompareWindowsArgs, compare_windows),
    ("resource_usage", ServiceArgs, resource_usage),
    ("container_status", OptionalServiceArgs, container_status),
    ("queue_status", NoArgs, queue_status),
    ("cache_status", NoArgs, cache_status),
]

__all__ = ["TOOLS", "AppService", "prom_instant", "prom_range"]
