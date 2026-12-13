"""get_active_alerts: firing and pending alerts from Prometheus (ALERTS, ALERTS_FOR_STATE)."""

from __future__ import annotations

import asyncio

from agent.tools.base import ToolContext, ago, clock_text
from agent.tools.metrics import NoArgs, prom_instant


async def get_active_alerts(ctx: ToolContext, a: NoArgs) -> tuple[str, str]:
    """Alerts firing or pending right now, with service, severity, category (symptom class) and
    since when. Alert names describe symptoms, not causes."""
    alerts, since = await asyncio.gather(
        prom_instant(ctx, "ALERTS"), prom_instant(ctx, "ALERTS_FOR_STATE")
    )
    query = "PromQL instant: ALERTS; ALERTS_FOR_STATE"
    started = {}
    for s in since.get("result", []):
        key = tuple(sorted((k, v) for k, v in s["metric"].items() if k != "__name__"))
        started[key] = float(s["value"][1])
    now = ctx.now()
    rows = []
    for alert in alerts.get("result", []):
        m = alert["metric"]
        key = tuple(sorted((k, v) for k, v in m.items() if k not in ("__name__", "alertstate")))
        t = started.get(key)
        rows.append(
            (
                m.get("alertstate") != "firing",
                t or now,
                f"{m.get('alertstate', '?')} {m.get('alertname', '?')} "
                f"service={m.get('service', '-')} severity={m.get('severity', '-')} "
                f"category={m.get('category', '-')} "
                + (f"since {clock_text(t)} ({ago(now - t)})" if t else "since ?"),
            )
        )
    if not rows:
        return "(no firing or pending alerts)", query
    rows.sort()
    firing = sum(1 for r in rows if not r[0])
    lines = [f"{firing} firing, {len(rows) - firing} pending"] + [r[2] for r in rows]
    return "\n".join(lines), query


TOOLS = [("get_active_alerts", NoArgs, get_active_alerts)]
