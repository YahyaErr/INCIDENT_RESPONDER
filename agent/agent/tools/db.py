"""Postgres session tools through the inspector's fixed views (/db/...); no SQL input."""

from __future__ import annotations

import json

from pydantic import Field

from agent.tools.base import Args, ToolContext, gateway_get, num
from agent.tools.logs import fit
from agent.tools.metrics import NoArgs, prom_instant


def _cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return num(value)
    return " ".join(str(value).split())


def _table(rows: list[dict], cols: list[str], width: int = 120) -> list[str]:
    return [" ".join(f"{c}={_cell(r.get(c))}" for c in cols)[:width] for r in rows]


async def db_sessions(ctx: ToolContext, a: NoArgs) -> tuple[str, str]:
    """Client sessions in Postgres grouped by application_name and state, with counts and the
    oldest state/transaction age per group, against max_connections."""
    query = "GET /db/sessions; PromQL instant: max(pg_settings_max_connections)"
    body = await gateway_get(ctx, "/db/sessions", {}, query)
    limit = await prom_instant(ctx, "max(pg_settings_max_connections)")
    found = limit.get("result", [])
    maxc = f" of max_connections {num(float(found[0]['value'][1]))}" if found else ""
    groups = sorted(body.get("groups", []), key=lambda g: -int(g.get("count") or 0))
    lines = [f"client sessions: {body.get('total')}{maxc}"]
    lines += fit(
        _table(
            groups,
            ["application_name", "state", "count", "max_state_age_seconds", "max_xact_age_seconds"],
        ),
        1350,
    )
    return "\n".join(lines), query


class SessionDetailArgs(Args):
    application_name: str = Field(
        pattern=r"^[\w .:()/-]{1,64}$", description="As shown by db_sessions, e.g. orders."
    )


async def db_session_detail(ctx: ToolContext, a: SessionDetailArgs) -> tuple[str, str]:
    """The sessions of one application_name: pid, role, state, backend_start, transaction age,
    wait event and the current or last query (truncated). Oldest transactions first. pid and
    backend_start are what a targeted pg_terminate needs."""
    query = f"GET /db/sessions/detail?application_name={a.application_name}"
    body = await gateway_get(
        ctx, "/db/sessions/detail", {"application_name": a.application_name}, query
    )
    sessions = sorted(body.get("sessions", []), key=lambda s: -(s.get("xact_age_seconds") or -1))
    for s in sessions:
        s["query"] = " ".join(str(s.get("query") or "").split())[:80]
    lines = [f"{body.get('application_name')}: {body.get('count')} sessions"]
    cols = ["pid", "role", "state", "backend_start", "xact_age_seconds", "wait_event", "query"]
    lines += fit(_table(sessions, cols, 220), 1350)
    return "\n".join(lines), query


async def db_locks(ctx: ToolContext, a: NoArgs) -> tuple[str, str]:
    """Sessions waiting on a lock and who blocks them (blocked and blocking pid, application,
    state, ages, queries)."""
    query = "GET /db/locks"
    body = await gateway_get(ctx, "/db/locks", {}, query)
    locks = body.get("locks", [])
    lines = [f"blocked sessions: {body.get('blocked')}"]
    lines += fit(
        [
            json.dumps(lock, separators=(",", ":"), default=str, sort_keys=True)[:300]
            for lock in locks
        ]
    )
    return "\n".join(lines), query


class LongTxArgs(Args):
    min_seconds: int = Field(default=30, ge=1, le=86400)


async def db_long_transactions(ctx: ToolContext, a: LongTxArgs) -> tuple[str, str]:
    """Transactions open longer than min_seconds (including idle in transaction), oldest first:
    pid, application, state, age and query."""
    query = f"GET /db/long-transactions?min_seconds={a.min_seconds}"
    body = await gateway_get(ctx, "/db/long-transactions", {"min_seconds": a.min_seconds}, query)
    txs = sorted(body.get("transactions", []), key=lambda s: -(s.get("xact_age_seconds") or 0))
    for s in txs:
        s["query"] = " ".join(str(s.get("query") or "").split())[:80]
    lines = [f"transactions open longer than {body.get('min_seconds')}s: {body.get('count')}"]
    lines += fit(_table(txs, ["pid", "application_name", "state", "xact_age_seconds", "query"]))
    return "\n".join(lines), query


TOOLS = [
    ("db_sessions", NoArgs, db_sessions),
    ("db_session_detail", SessionDetailArgs, db_session_detail),
    ("db_locks", NoArgs, db_locks),
    ("db_long_transactions", LongTxArgs, db_long_transactions),
]
