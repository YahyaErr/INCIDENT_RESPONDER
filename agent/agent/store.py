"""Incident store on ops-db: incidents, append-only events, proposals (psycopg 3, async).

The LangGraph checkpointer shares the database but not these tables. Events are the record a
human reads (make incident id=); checkpoints are what the graph resumes from.
"""

from __future__ import annotations

import json
from datetime import datetime
from importlib import resources
from typing import Any, Literal, get_args

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

EventType = Literal[
    "alert_received",
    "alert_resolved",
    "incident_queued",
    "incident_started",
    "resumed",
    "stage_started",
    "llm_call",
    "tool_call",
    "tool_result",
    "stage_output",
    "validation_error",
    "guard_decision",
    "proposal_created",
    "approval_decision",
    "action_result",
    "verification_check",
    "verification_result",
    "escalated",
    "postmortem_written",
    "error",
    "closed",
]
EVENT_TYPES: frozenset[str] = frozenset(get_args(EventType))
ACTIVE = ("open", "awaiting_approval")


def _dumps(value: Any) -> str:
    return json.dumps(value, default=str)


class Store:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self.pool = pool

    async def migrate(self) -> list[str]:
        """Apply agent/migrations/*.sql once each, in order. Returns the versions applied."""
        applied: list[str] = []
        files = sorted(
            f for f in resources.files("agent.migrations").iterdir() if f.name.endswith(".sql")
        )
        async with self.pool.connection() as conn, conn.transaction():
            # One migrator at a time (two orchestrators starting together).
            await conn.execute("select pg_advisory_xact_lock(hashtext('agent_migrations'))")
            await conn.execute(
                "create table if not exists agent_migrations"
                " (version text primary key, applied_at timestamptz not null default now())"
            )
            cur = await conn.execute("select version from agent_migrations")
            done = {row[0] for row in await cur.fetchall()}
            for f in files:
                version = f.name.removesuffix(".sql")
                if version in done:
                    continue
                await conn.execute(f.read_text())
                await conn.execute("insert into agent_migrations (version) values (%s)", [version])
                applied.append(version)
        return applied

    # --- events -------------------------------------------------------------------------------

    async def append(
        self, incident_id: str, type_: str, payload: dict[str, Any] | None = None
    ) -> int:
        """Append one event; returns its seq (1, 2, ... per incident, no gaps)."""
        if type_ not in EVENT_TYPES:
            raise ValueError(f"unknown event type {type_!r}")
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute("select pg_advisory_xact_lock(hashtext(%s))", [incident_id])
            cur = await conn.execute(
                "insert into events (incident_id, seq, type, payload)"
                " select %s, coalesce(max(seq), 0) + 1, %s, %s from events where incident_id = %s"
                " returning seq",
                [incident_id, type_, Jsonb(payload or {}, dumps=_dumps), incident_id],
            )
            row = await cur.fetchone()
        assert row is not None
        return int(row[0])

    async def events(self, incident_id: str, types: list[str] | None = None) -> list[dict]:
        sql = "select seq, ts, type, payload from events where incident_id = %s"
        args: list[Any] = [incident_id]
        if types:
            sql += " and type = any(%s)"
            args.append(types)
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(sql + " order by seq", args)
            return list(await cur.fetchall())

    # --- incidents ----------------------------------------------------------------------------

    async def create_incident(
        self, incident_id: str, mode: str, t0: datetime, status: str = "open"
    ) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "insert into incidents (id, status, mode, t0) values (%s, %s, %s, %s)",
                [incident_id, status, mode, t0],
            )

    async def update_incident(self, incident_id: str, **fields: Any) -> None:
        allowed = {"status", "t0", "resolved_at", "outcome", "closed_at"}
        if not fields or set(fields) - allowed:
            raise ValueError(f"cannot update {sorted(set(fields) - allowed)}")
        cols = ", ".join(f"{k} = %s" for k in fields)
        async with self.pool.connection() as conn:
            await conn.execute(
                f"update incidents set {cols} where id = %s", [*fields.values(), incident_id]
            )

    async def incident(self, incident_id: str) -> dict | None:
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute("select * from incidents where id = %s", [incident_id])
            return await cur.fetchone()

    async def incidents(self, limit: int = 50) -> list[dict]:
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute("select * from incidents order by created_at desc limit %s", [limit])
            return list(await cur.fetchall())

    async def open_count(self) -> int:
        """Incidents not closed (queued, open, awaiting approval): agent_open_incidents."""
        async with self.pool.connection() as conn:
            cur = await conn.execute("select count(*) from incidents where status <> 'closed'")
            row = await cur.fetchone()
            return int(row[0]) if row else 0

    async def active_incidents(self) -> list[dict]:
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "select * from incidents where status = any(%s) order by created_at", [list(ACTIVE)]
            )
            return list(await cur.fetchall())

    async def next_queued(self) -> dict | None:
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "select * from incidents where status = 'queued' order by created_at limit 1"
            )
            return await cur.fetchone()

    async def correlated(self, services: set[str], since: datetime) -> str | None:
        """Newest incident not closed, created since `since`, sharing a service with `services`."""
        if not services:
            return None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "select i.id from incidents i"
                " where i.status <> 'closed' and i.created_at >= %s and exists ("
                "   select 1 from events e where e.incident_id = i.id"
                "   and e.type = 'alert_received' and e.payload->>'service' = any(%s))"
                " order by i.created_at desc limit 1",
                [since, sorted(services)],
            )
            row = await cur.fetchone()
        return row[0] if row else None

    async def alert_incident(self, fingerprint: str, starts_at: str) -> str | None:
        """The incident that already recorded this alert (same fingerprint and startsAt)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "select incident_id from events where type = 'alert_received'"
                " and payload->>'fingerprint' = %s and payload->>'starts_at' = %s"
                " order by ts desc limit 1",
                [fingerprint, starts_at],
            )
            row = await cur.fetchone()
        return row[0] if row else None

    # --- proposals ----------------------------------------------------------------------------

    async def create_proposal(self, proposal_id: str, incident_id: str, actions: list) -> bool:
        """Insert a pending proposal; False if it already exists (a resumed node re-runs)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "insert into proposals (id, incident_id, actions) values (%s, %s, %s)"
                " on conflict (id) do nothing",
                [proposal_id, incident_id, Jsonb(actions, dumps=_dumps)],
            )
            return cur.rowcount == 1

    async def proposal(self, proposal_id: str) -> dict | None:
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute("select * from proposals where id = %s", [proposal_id])
            return await cur.fetchone()

    async def proposals(self, status: str | None = None, limit: int = 50) -> list[dict]:
        sql, args = "select * from proposals", []
        if status:
            sql += " where status = %s"
            args.append(status)
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(sql + " order by created_at desc limit %s", [*args, limit])
            return list(await cur.fetchall())

    async def decide_proposal(
        self, proposal_id: str, status: str, decided_by: str, reason: str | None
    ) -> bool:
        """pending -> approved | rejected | timeout. False if it was not pending (decided once)."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "update proposals set status = %s, decided_by = %s, reason = %s,"
                " decided_at = now() where id = %s and status = 'pending'",
                [status, decided_by, reason, proposal_id],
            )
            return cur.rowcount == 1

    async def stale_proposals(self, older_than: datetime) -> list[dict]:
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "select * from proposals where status = 'pending' and created_at < %s",
                [older_than],
            )
            return list(await cur.fetchall())
