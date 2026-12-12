"""Incident store on Postgres: append-only events, per-incident seq, proposals decided once."""

import asyncio
from datetime import UTC, datetime

import psycopg
import pytest


def test_events_are_numbered_per_incident_and_append_only(harness):
    async def body():
        async with harness as h:
            s = h.store
            await s.create_incident("inc-a", "staged", datetime.now(UTC))
            await s.create_incident("inc-b", "staged", datetime.now(UTC))
            seqs = await asyncio.gather(
                *(s.append("inc-a", "tool_call", {"i": i}) for i in range(20))
            )
            assert sorted(seqs) == list(range(1, 21))
            assert await s.append("inc-b", "stage_started", {}) == 1
            with pytest.raises(ValueError):
                await s.append("inc-a", "made_up", {})
            async with s.pool.connection() as conn:
                for sql in (
                    "update events set payload = '{}' where incident_id = 'inc-a'",
                    "delete from events where incident_id = 'inc-a'",
                    "truncate events",
                ):
                    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                        await conn.execute(sql)
                    await conn.rollback()
            assert len(await s.events("inc-a")) == 20

    asyncio.run(body())


def test_migrations_apply_once(harness):
    async def body():
        async with harness as h:
            assert await h.store.migrate() == []

    asyncio.run(body())


def test_a_proposal_is_decided_once(harness):
    async def body():
        async with harness as h:
            s = h.store
            await s.create_incident("inc-a", "staged", datetime.now(UTC))
            assert await s.create_proposal("inc-a-p1", "inc-a", [{"action": "restart"}])
            assert not await s.create_proposal("inc-a-p1", "inc-a", [])
            assert await s.decide_proposal("inc-a-p1", "approved", "alice", None)
            assert not await s.decide_proposal("inc-a-p1", "rejected", "bob", "no")
            p = await s.proposal("inc-a-p1")
            assert p["status"] == "approved" and p["decided_by"] == "alice"
            assert p["actions"] == [{"action": "restart"}]

    asyncio.run(body())
