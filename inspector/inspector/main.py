"""Inspector: fixed, read-only views of Postgres sessions and locks for the responder.

GET /db/sessions                              client sessions grouped by application and state
GET /db/sessions/detail?application_name=     sessions of one application (query cut to 200 chars)
GET /db/locks                                 blocked sessions and the sessions blocking them
GET /db/long-transactions?min_seconds=30      transactions open longer than min_seconds

Connects as responder_read (pg_read_all_stats, no table access; pg_hba: inspect-db only). No
endpoint accepts SQL: every query is a constant, inputs are validated and bound as parameters.
Reached through the read gateway (/db/*). Every query runs in a read-only transaction with a
statement timeout.
"""

import json
from contextlib import asynccontextmanager
from decimal import Decimal

import asyncpg
from fastapi import Query

from common import db
from common.app import create_app
from common.config import BaseServiceSettings


class Settings(BaseServiceSettings):
    db_pool_min: int = 1
    db_pool_max: int = 1  # role connection limit is 2: one pooled + one spare for a reconnect
    statement_timeout_ms: int = 5000


settings = Settings()
QUERY_CHARS = 200
MAX_ROWS = 200

# Client sessions only (no autovacuum, walwriter, ...), and never this inspector's own query.
CLIENTS = "backend_type = 'client backend' and pid <> pg_backend_pid()"

SESSIONS = f"""
select coalesce(nullif(application_name, ''), '(none)') as application_name,
       coalesce(state, '(unknown)') as state,
       count(*) as count,
       round(extract(epoch from max(now() - xact_start))::numeric, 1) as max_xact_age_seconds,
       round(extract(epoch from max(now() - state_change))::numeric, 1) as max_state_age_seconds,
       round(extract(epoch from max(now() - backend_start))::numeric, 1)
           as max_backend_age_seconds
from pg_stat_activity
where {CLIENTS}
group by 1, 2
order by count desc, 1, 2
"""

DETAIL = f"""
select pid, usename as role, coalesce(state, '(unknown)') as state, backend_start, xact_start,
       state_change, wait_event_type, wait_event,
       round(extract(epoch from now() - xact_start)::numeric, 1) as xact_age_seconds,
       left(query, {QUERY_CHARS}) as query
from pg_stat_activity
where {CLIENTS} and coalesce(nullif(application_name, ''), '(none)') = $1
order by backend_start
limit {MAX_ROWS}
"""

LOCKS = f"""
with blocked as (
    select pid, pg_blocking_pids(pid) as blocking
    from pg_stat_activity
    where {CLIENTS} and cardinality(pg_blocking_pids(pid)) > 0
)
select b.pid as blocked_pid, a.application_name as blocked_application, a.state as blocked_state,
       a.wait_event_type, a.wait_event,
       round(extract(epoch from now() - a.state_change)::numeric, 1) as waiting_seconds,
       left(a.query, {QUERY_CHARS}) as blocked_query,
       b.blocking as blocking_pids,
       (select coalesce(json_agg(json_build_object(
                'pid', s.pid, 'application_name', s.application_name, 'state', s.state,
                'xact_age_seconds',
                round(extract(epoch from now() - s.xact_start)::numeric, 1),
                'query', left(s.query, {QUERY_CHARS}))), '[]'::json)
        from pg_stat_activity s where s.pid = any(b.blocking)) as blocking
from blocked b join pg_stat_activity a on a.pid = b.pid
order by waiting_seconds desc nulls last
limit {MAX_ROWS}
"""

LONG_TX = f"""
select pid, application_name, usename as role, coalesce(state, '(unknown)') as state,
       backend_start, xact_start,
       round(extract(epoch from now() - xact_start)::numeric, 1) as xact_age_seconds,
       wait_event_type, wait_event, left(query, {QUERY_CHARS}) as query
from pg_stat_activity
where {CLIENTS} and xact_start is not null and now() - xact_start > make_interval(secs => $1)
order by xact_start
limit {MAX_ROWS}
"""


@asynccontextmanager
async def lifespan(app):
    await db.init_pool(settings)
    yield
    await db.close_pool()


app = create_app(settings, lifespan=lifespan)


def _row(record: asyncpg.Record) -> dict:
    out = {}
    for key, value in record.items():
        if hasattr(value, "isoformat"):
            value = value.isoformat(timespec="seconds")
        elif isinstance(value, Decimal):
            value = float(value)
        out[key] = value
    return out


async def _fetch(sql: str, *args) -> list[dict]:
    async with db.connection() as conn, conn.transaction(readonly=True):
        await conn.execute(f"set local statement_timeout = {int(settings.statement_timeout_ms)}")
        rows = await conn.fetch(sql, *args)
    return [_row(r) for r in rows]


def _decode_json(rows: list[dict], key: str) -> list[dict]:
    for r in rows:
        if isinstance(r.get(key), str):
            r[key] = json.loads(r[key])
    return rows


@app.get("/db/sessions")
async def sessions() -> dict:
    groups = await _fetch(SESSIONS)
    return {"total": sum(g["count"] for g in groups), "groups": groups}


@app.get("/db/sessions/detail")
async def sessions_detail(
    application_name: str = Query(min_length=1, max_length=64, pattern=r"^[\w .:()/-]+$"),
) -> dict:
    rows = await _fetch(DETAIL, application_name)
    return {"application_name": application_name, "count": len(rows), "sessions": rows}


@app.get("/db/locks")
async def locks() -> dict:
    rows = _decode_json(await _fetch(LOCKS), "blocking")
    return {"blocked": len(rows), "locks": rows}


@app.get("/db/long-transactions")
async def long_transactions(min_seconds: int = Query(default=30, ge=1, le=86400)) -> dict:
    rows = await _fetch(LONG_TX, float(min_seconds))
    return {"min_seconds": min_seconds, "count": len(rows), "transactions": rows}
