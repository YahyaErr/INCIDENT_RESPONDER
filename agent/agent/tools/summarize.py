"""Turning raw series and log lines into short summaries, in code (the model never sees raw data).

series_stats   last/min/max/mean, trend (least-squares slope per minute) and the one change point
               that best splits the series in two (smallest total squared error)
signature      an error log record reduced to (type, message with numbers/ids replaced, frame)
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any

from agent.tools.base import clock_text, labels_text, num

MIN_SIDE = 3  # points on each side of a change point


@dataclass
class Stats:
    points: int
    first_t: float
    last_t: float
    last: float
    min: float
    max: float
    mean: float
    slope_per_min: float
    shift: tuple[float, float, float] | None  # (time, mean before, mean after)


def _finite(values: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return [(t, v) for t, v in values if math.isfinite(v)]


def series_stats(raw: list[tuple[float, float]]) -> Stats | None:
    values = _finite(raw)
    if not values:
        return None
    ts = [t for t, _ in values]
    vs = [v for _, v in values]
    n = len(vs)
    mean = sum(vs) / n
    slope = 0.0
    if n >= 2:
        tm = sum(ts) / n
        var = sum((t - tm) ** 2 for t in ts)
        if var > 0:
            slope = sum((t - tm) * (v - mean) for t, v in values) / var * 60
    return Stats(n, ts[0], ts[-1], vs[-1], min(vs), max(vs), mean, slope, change_point(values))


def change_point(values: list[tuple[float, float]]) -> tuple[float, float, float] | None:
    """The split minimising the squared error of two flat segments, if it is a real shift."""
    n = len(values)
    if n < 2 * MIN_SIDE:
        return None
    vs = [v for _, v in values]
    prefix, prefix_sq = [0.0], [0.0]
    for v in vs:
        prefix.append(prefix[-1] + v)
        prefix_sq.append(prefix_sq[-1] + v * v)

    def sse(a: int, b: int) -> float:
        s, sq, k = prefix[b] - prefix[a], prefix_sq[b] - prefix_sq[a], b - a
        return sq - s * s / k

    total = sse(0, n)
    best_k, best = None, total
    for k in range(MIN_SIDE, n - MIN_SIDE + 1):
        cost = sse(0, k) + sse(k, n)
        if cost < best:
            best_k, best = k, cost
    if best_k is None:
        return None
    before = prefix[best_k] / best_k
    after = (prefix[n] - prefix[best_k]) / (n - best_k)
    scale = max(abs(before), abs(after))
    # a shift worth naming: removes most of the variance and moves the level by >= 20%
    if scale == 0 or abs(after - before) < 0.2 * scale or best > 0.5 * total:
        return None
    return values[best_k][0], before, after


def stats_text(s: Stats) -> str:
    parts = [
        f"last={num(s.last)}",
        f"min={num(s.min)}",
        f"max={num(s.max)}",
        f"mean={num(s.mean)}",
    ]
    if s.slope_per_min and abs(s.slope_per_min) * 10 > 0.05 * max(abs(s.mean), 1e-12):
        parts.append(f"trend={'+' if s.slope_per_min > 0 else ''}{num(s.slope_per_min)}/min")
    if s.shift:
        t, a, b = s.shift
        parts.append(f"shift at {clock_text(t)}: {num(a)} -> {num(b)}")
    return " ".join(parts)


def matrix_lines(result: list[dict[str, Any]], top: int = 10) -> list[str]:
    """Prometheus/Loki matrix -> one line per series, the largest first."""
    rows = []
    for series in result:
        s = series_stats([(float(t), float(v)) for t, v in series.get("values", [])])
        if s:
            rows.append((s, labels_text(series.get("metric", {}))))
    rows.sort(key=lambda r: -abs(r[0].max))
    lines = [f"{label or '{}'}: {stats_text(s)}" for s, label in rows[:top]]
    if len(rows) > top:
        lines.append(f"(+{len(rows) - top} more series, smaller max; narrow with labels)")
    if rows:
        lo, hi = min(r[0].first_t for r in rows), max(r[0].last_t for r in rows)
        lines.insert(0, f"{len(rows)} series, {clock_text(lo)}..{clock_text(hi)}")
    return lines


def vector_lines(result: list[dict[str, Any]], top: int = 15) -> list[str]:
    rows = []
    for series in result:
        try:
            value = float(series["value"][1])
        except (KeyError, IndexError, ValueError):
            continue
        rows.append((value, labels_text(series.get("metric", {}))))
    rows.sort(key=lambda r: -abs(r[0]) if math.isfinite(r[0]) else 0)
    lines = [f"{num(v):>10}  {label or '{}'}" for v, label in rows[:top]]
    if len(rows) > top:
        lines.append(f"(+{len(rows) - top} more series)")
    return lines


def prom_lines(data: dict[str, Any]) -> list[str]:
    kind, result = data.get("resultType"), data.get("result")
    if kind in ("scalar", "string"):
        return [str(result[1])]
    if not result:
        return ["(no data)"]
    return matrix_lines(result) if kind == "matrix" else vector_lines(result)


# ------------------------------------------------------------------------------ log lines ---

_NORMALISE = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<id>"),
    (re.compile(r"\b0x[0-9a-f]+\b", re.I), "<hex>"),
    (re.compile(r"\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\d+(\.\d+)?"), "<n>"),
]
_FRAME = re.compile(r'File "([^"]+)", line (\d+), in (\S+)')


def normalise(message: str) -> str:
    for pattern, repl in _NORMALISE:
        message = pattern.sub(repl, message)
    return " ".join(message.split())[:160]


def parse_record(line: str) -> dict[str, Any]:
    try:
        rec = json.loads(line)
    except ValueError:
        return {"msg": line.strip()}
    return rec if isinstance(rec, dict) else {"msg": line.strip()}


def last_frame(stack: str | None) -> str | None:
    frames = _FRAME.findall(stack or "")
    if not frames:
        return None
    path, line, func = frames[-1]
    return f"{path.rsplit('/', 1)[-1]}:{line} in {func}"


def record_text(rec: dict[str, Any], width: int = 220) -> str:
    parts = [str(rec.get("level", "")), str(rec.get("msg", ""))]
    err = rec.get("error")
    if isinstance(err, dict):
        frame = last_frame(err.get("stack"))
        parts.append(
            f"[{err.get('type')}: {err.get('message')}" + (f" @ {frame}]" if frame else "]")
        )
    for key in ("status", "duration_ms", "version", "trace_id"):
        if key in rec:
            parts.append(f"{key}={rec[key]}")
    return " ".join(" ".join(str(p).split()) for p in parts if p)[:width]


@dataclass
class Signature:
    service: str
    type: str
    message: str
    frame: str | None
    count: int = 0
    first: float = math.inf
    last: float = 0.0
    versions: set[str] = field(default_factory=set)
    routes: set[str] = field(default_factory=set)
    example_trace: str | None = None


def signatures(rows: list[tuple[float, str, str]]) -> list[Signature]:
    """rows: (epoch seconds, service, raw line) -> signatures, most frequent first."""
    groups: dict[tuple, Signature] = {}
    for t, service, line in rows:
        rec = parse_record(line)
        err = rec.get("error") if isinstance(rec.get("error"), dict) else {}
        etype = str(err.get("type") or "-")
        message = normalise(str(err.get("message") or rec.get("msg") or ""))
        frame = last_frame(err.get("stack"))
        key = (service, etype, message, frame)
        sig = groups.setdefault(key, Signature(service, etype, message, frame))
        sig.count += 1
        sig.first, sig.last = min(sig.first, t), max(sig.last, t)
        if rec.get("version"):
            sig.versions.add(str(rec["version"]))
        if rec.get("route"):
            sig.routes.add(str(rec["route"]))
        if rec.get("trace_id") and not sig.example_trace:
            sig.example_trace = str(rec["trace_id"])
    return sorted(groups.values(), key=lambda s: (-s.count, s.first))
