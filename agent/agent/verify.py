"""verify: did the fix work? Code compares the SLOs of every affected service, nothing else.

Every VERIFY_INTERVAL (15 s) one check reads, through the read gateway:
  - per affected service with an SLO (catalog/slos.yaml): error ratio and p95 latency against the
    SLO (no traffic counts as meeting it); for the notifier, queue depth and time since the last
    job; mock-provider is external and has no SLO of ours;
  - firing non-info alerts on any affected component (postgres and redis included).
Recovered = every check passed continuously for VERIFY_HOLD_MIN (3); not recovered when
VERIFY_TIMEOUT_MIN (10) passes first. resolved_at = the start of the passing stretch.
Affected = triage's affected services, the hypothesis' service, the services of the alerts and
of the actions.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

import yaml

from agent.stages import Deps
from agent.state import State
from agent.tools.base import ToolContext, ToolError
from agent.tools.metrics import prom_instant
from agent.tools.vocab import COMPONENTS


def affected(state: State) -> list[str]:
    found: set[str] = set()
    found |= set((state.get("triage") or {}).get("affected_services") or [])
    hypothesis = (state.get("plan") or {}).get("hypothesis") or {}
    if hypothesis.get("service"):
        found.add(hypothesis["service"])
    for alert in state.get("alerts") or []:
        if alert.get("service"):
            found.add(alert["service"])
    for action in (state.get("plan") or {}).get("actions") or []:
        service = (action.get("params") or {}).get("service")
        if service:
            found.add(service)
    return sorted(s for s in found if s in COMPONENTS)


def slo_queries(services: list[str], slos: dict[str, Any]) -> list[tuple[str, str, float]]:
    """(label, PromQL, maximum) for every SLO of the affected services."""
    out = []
    for svc in services:
        slo = (slos.get("services") or {}).get(svc) or {}
        if slo.get("external"):
            continue
        checks = {
            "error_ratio_max": (
                "error ratio",
                f'service:http_error_ratio:rate1m{{service="{svc}"}}',
            ),
            "latency_p95_seconds": (
                "p95 latency",
                f'service:http_latency_p95:1m{{service="{svc}"}}',
            ),
            "queue_depth_max": ("queue depth", 'redis_key_size{key="notifications"}'),
            "max_seconds_without_job": (
                "seconds since last job",
                # like NotifierStalled: only while jobs wait (an idle queue is healthy)
                f'(time() - max(last_job_processed_timestamp_seconds{{service="{svc}"}}))'
                ' and on() (redis_key_size{key="notifications"} > 0)',
            ),
        }
        for key, (label, query) in checks.items():
            if key in slo:
                out.append((f"{svc} {label}", query, float(slo[key])))
    return out


async def one_check(ctx: ToolContext, services: list[str], slos: dict) -> dict[str, Any]:
    values: dict[str, Any] = {}
    failing: list[str] = []
    for label, query, limit in slo_queries(services, slos):
        try:
            data = await prom_instant(ctx, query)
        except ToolError as exc:
            failing.append(f"{label}: unreadable ({exc})")
            continue
        numbers = [float(s["value"][1]) for s in data.get("result", [])]
        finite = [n for n in numbers if math.isfinite(n)]
        value = max(finite) if finite else None  # no data / NaN: no traffic -> meets the SLO
        values[label] = value
        if value is not None and value > limit:
            failing.append(f"{label} {value:.4g} > {limit:g}")
    try:
        alerts = await prom_instant(ctx, 'ALERTS{alertstate="firing", severity!="info"}')
        firing = sorted(
            f"{s['metric'].get('alertname')}({s['metric'].get('service', '-')})"
            for s in alerts.get("result", [])
            if s["metric"].get("service") in services
        )
    except ToolError as exc:
        firing = [f"alerts unreadable ({exc})"]
    values["firing_alerts"] = firing
    failing += [f"alert firing: {a}" for a in firing]
    return {"ok": not failing, "failing": failing, "values": values}


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def verify_node(deps: Deps):
    async def verify(state: State) -> dict[str, Any]:
        iid = state["incident_id"]
        cfg = deps.config
        services = affected(state)
        slos = yaml.safe_load((deps.catalog_dir / "slos.yaml").read_text()) or {}
        ctx = await deps.tool_context(state)
        started = deps.clock()
        passing_since: float | None = None
        n = 0
        last: dict[str, Any] = {}
        while True:
            n += 1
            last = await one_check(ctx, services, slos)
            now = deps.clock()
            passing_since = (passing_since or now) if last["ok"] else None
            held = now - passing_since if passing_since is not None else 0.0
            await deps.record(iid, "verification_check", {"n": n, "held_s": round(held), **last})
            if passing_since is not None and held >= cfg.verify_hold_s:
                recovered = True
                break
            if now - started >= cfg.verify_timeout_s:
                recovered = False
                break
            await deps.sleep(cfg.verify_interval_s)
        verification = {
            "recovered": recovered,
            "services": services,
            "checks": n,
            "seconds": round(deps.clock() - started),
            "failing": last.get("failing", []),
            "resolved_at": iso(passing_since) if recovered and passing_since else None,
            "attempt": state.get("fix_attempts", 0),
        }
        await deps.record(iid, "verification_result", verification)
        return {"verification": verification}

    verify.__name__ = "verify"
    return verify
