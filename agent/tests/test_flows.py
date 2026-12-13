"""Whole incidents with every real node (stages, guard, approval, execute, verify, escalate,
postmortem): scripted chat model, fake read gateway and executor, fake clock, real Postgres.

Paths: happy path; guard refusal then success; guard refuses three times; human rejection;
approval timeout; verification fails, re-diagnosis, success; verification fails twice ->
escalate; a failed action; crash during execute and resume.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

from fakes import (
    ROLLBACK,
    Answer,
    Clock,
    FakeLLM,
    FakeSystem,
    Say,
    Tool,
    hypothesis,
    make_deps,
    plan_answer,
    staged_script,
)
from test_orchestrator import T0, webhook

from agent.graph import build_graph
from agent.nodes import assemble
from agent.orchestrator import Orchestrator, Settings

TOKEN = "eyJhbGciOiJFZERTQSJ9.eyJqdGkiOiIxIn0.c2ln"
FIXED = {"rollback": {"errors": 0.0}}


class World:
    """One incident's surroundings, shared by the orchestrators of a test (a restart keeps the
    database, the fake system and the clock)."""

    def __init__(self, h, script, system=None, mode="staged", **config):
        self.h, self.mode, self.config = h, mode, config
        self.llm = FakeLLM(script)
        self.system = system or FakeSystem(fixes=FIXED)
        self.clock = Clock()
        self.wall = {"t": T0 + timedelta(minutes=2)}

    async def orchestrator(self, **settings) -> Orchestrator:
        deps = make_deps(self.h.store, self.llm, self.system, clock=self.clock, **self.config)
        graph = build_graph(assemble(self.h.store, self.mode, deps=deps), self.mode)
        return Orchestrator(
            self.h.store,
            graph.compile(checkpointer=await self.h.saver()),
            Settings(mode=self.mode, **settings),
            lambda: self.wall["t"],
        )


async def open_incident(world: World, **settings):
    orch = await world.orchestrator(**settings)
    [res] = await orch.receive(webhook())
    await orch.drain()
    return orch, res["incident_id"]


async def approve(orch, h, approver="alice"):
    [p] = await h.store.proposals("pending")
    tokens = [TOKEN] * len(p["actions"])
    await orch.decide(p["id"], {"decision": "approve", "approver": approver, "tokens": tokens})
    await orch.drain()
    return p


async def kinds(h, iid, kind):
    return [e["payload"] for e in await h.store.events(iid, [kind])]


def test_happy_path_resolves(harness):
    async def body():
        async with harness as h:
            world = World(h, staged_script())
            orch, iid = await open_incident(world)
            [guard] = await kinds(h, iid, "guard_decision")
            assert guard["passed"] and guard["checks"][0]["dry_run"]["status"] == 200
            p = await approve(orch, h)
            assert p["id"] == f"{iid}-p1"

            [done] = world.system.executed
            assert done["action"] == "rollback"
            assert done["body"] == {"incident_id": iid, "service": "payments", "tag": "1.0.0"}
            assert done["token"] == f"Bearer {TOKEN}" and done["responder"] == "agent-staged"
            [result] = await kinds(h, iid, "action_result")
            assert result["ok"] and result["audit_id"] == 7

            checks = await kinds(h, iid, "verification_check")
            assert all(c["ok"] for c in checks)
            assert checks[-1]["held_s"] >= 180 and len(checks) == 13  # every 15 s for 3 min
            [verdict] = await kinds(h, iid, "verification_result")
            assert verdict["recovered"] and "payments" in verdict["services"]

            inc = await h.store.incident(iid)
            assert inc["status"] == "closed" and inc["outcome"] == "resolved"
            assert inc["resolved_at"] is not None
            assert TOKEN not in json.dumps(await h.store.events(iid), default=str)

    asyncio.run(body())


def test_guard_refusal_goes_back_to_plan_then_passes(harness):
    async def body():
        async with harness as h:
            restart_db = {"action": "restart", "service": "postgres"}
            script = staged_script(plan=[
                Say(), plan_answer(restart_db, evidence=("E2",)),
                Say(), plan_answer(ROLLBACK, evidence=("E2",)),
            ])  # fmt: skip
            world = World(h, script)
            orch, iid = await open_incident(world)
            first, second = await kinds(h, iid, "guard_decision")
            assert not first["passed"] and "postgres is never changed" in first["problems"][0]
            assert "dry_run" not in first["checks"][0]  # policy refused before any dry run
            assert second["passed"]
            # the second plan saw why the first was refused
            assert "The guard refused the previous plan" in world.llm.seen["plan"][-1][1].content
            await approve(orch, h)
            assert (await h.store.incident(iid))["outcome"] == "resolved"

    asyncio.run(body())


def test_low_confidence_and_executor_refusals_are_guard_problems(harness):
    async def body():
        async with harness as h:
            unsure = Answer({"hypotheses": [hypothesis(confidence=0.5, evidence=("E2",))]})
            system = FakeSystem(refuse={"rollback": (409, "a migration lies between the versions")})
            script = staged_script(
                root_cause=[Say(), unsure],
                plan=[Say(), plan_answer(ROLLBACK, evidence=("E2",))] * 3,
            )
            world = World(h, script, system=system)
            orch, iid = await open_incident(world)
            decisions = await kinds(h, iid, "guard_decision")
            assert len(decisions) == 3 and not any(d["passed"] for d in decisions)
            problems = decisions[0]["problems"]
            assert any("confidence is 0.50, below 0.7" in p for p in problems)
            assert any("dry run refused (HTTP 409)" in p for p in problems)
            inc = await h.store.incident(iid)
            assert inc["status"] == "closed" and inc["outcome"] == "escalated"
            [esc] = await kinds(h, iid, "escalated")
            assert esc["reason"].startswith("guard refused the plan 3 times")
            assert await h.store.proposals() == []

    asyncio.run(body())


def test_human_rejection_escalates(harness):
    async def body():
        async with harness as h:
            world = World(h, staged_script())
            orch, iid = await open_incident(world)
            [p] = await h.store.proposals("pending")
            await orch.decide(
                p["id"], {"decision": "reject", "approver": "bob", "reason": "wrong release"}
            )
            await orch.drain()
            assert world.system.executed == []
            [esc] = await kinds(h, iid, "escalated")
            assert esc["reason"] == "proposal reject: wrong release"
            assert (await h.store.incident(iid))["outcome"] == "escalated"

    asyncio.run(body())


def test_approval_timeout_escalates(harness):
    async def body():
        async with harness as h:
            world = World(h, staged_script())
            orch, iid = await open_incident(world, approval_timeout_min=15)
            assert await orch.expire_proposals() == []
            world.wall["t"] = datetime.now(UTC) + timedelta(minutes=16)  # created_at is DB time
            assert await orch.expire_proposals() == [f"{iid}-p1"]
            await orch.drain()
            [esc] = await kinds(h, iid, "escalated")
            assert esc["reason"].startswith("proposal timeout")
            assert world.system.executed == []
            assert (await h.store.proposal(f"{iid}-p1"))["status"] == "timeout"

    asyncio.run(body())


def test_failed_verification_rediagnoses_then_resolves(harness):
    async def body():
        async with harness as h:
            restart = {"action": "restart", "service": "payments"}
            script = staged_script()
            script["plan"] = [Say(), plan_answer(restart, evidence=("E2",))]
            script["root_cause"] += [Say(), Answer({"hypotheses": [hypothesis(evidence=("E2",))]})]
            script["plan"] += [Say(), plan_answer(ROLLBACK, evidence=("E2",))]
            world = World(h, script)  # a restart changes nothing; a rollback fixes it
            orch, iid = await open_incident(world)
            await approve(orch, h)
            first = (await kinds(h, iid, "verification_result"))[0]
            assert not first["recovered"] and first["seconds"] >= 600
            assert any("payments error ratio" in f for f in first["failing"])
            # re-diagnosed with the failed fix in the case file, new proposal p2
            assert "Verification after the fix" in world.llm.seen["root_cause"][-1][1].content
            p2 = await approve(orch, h)
            assert p2["id"] == f"{iid}-p2"
            assert [e["action"] for e in world.system.executed] == ["restart", "rollback"]
            inc = await h.store.incident(iid)
            assert inc["outcome"] == "resolved"

    asyncio.run(body())


def test_verification_failing_twice_escalates(harness):
    async def body():
        async with harness as h:
            script = staged_script()
            script["root_cause"] += [Say(), Answer({"hypotheses": [hypothesis(evidence=("E2",))]})]
            script["plan"] += [Say(), plan_answer(ROLLBACK, evidence=("E2",))]
            world = World(h, script, system=FakeSystem())  # nothing fixes it
            orch, iid = await open_incident(world)
            await approve(orch, h)
            await approve(orch, h)
            results = await kinds(h, iid, "verification_result")
            assert [r["recovered"] for r in results] == [False, False]
            [esc] = await kinds(h, iid, "escalated")
            assert esc["reason"] == "not recovered after 2 fix attempts"
            assert (await h.store.incident(iid))["outcome"] == "escalated"

    asyncio.run(body())


def test_failed_action_escalates_without_verifying(harness):
    async def body():
        async with harness as h:
            world = World(h, staged_script(), system=FakeSystem(fail_actions={"rollback"}))
            orch, iid = await open_incident(world)
            await approve(orch, h)
            [result] = await kinds(h, iid, "action_result")
            assert not result["ok"] and result["status"] == 500
            assert await kinds(h, iid, "verification_check") == []
            [esc] = await kinds(h, iid, "escalated")
            assert esc["reason"] == "action failed: rollback: target not healthy"

    asyncio.run(body())


def test_crash_during_execute_resumes_after_restart(harness):
    async def body():
        async with harness as h:
            system = FakeSystem(fixes=FIXED, crash_once={"rollback"})
            world = World(h, staged_script(), system=system)
            first, iid = await open_incident(world)
            await approve(first, h)  # the executor call "kills" the process
            assert [e["type"] for e in await h.store.events(iid, ["error"])] == ["error"]
            assert (await h.store.incident(iid))["status"] == "open"
            del first

            second = await world.orchestrator()  # new process, same database
            assert await second.recover() == [iid]
            await second.drain()
            assert [e["action"] for e in system.executed] == ["rollback"]
            inc = await h.store.incident(iid)
            assert inc["outcome"] == "resolved"
            started = [p["stage"] for p in await kinds(h, iid, "stage_started")]
            assert started.count("triage") == 1 and started.count("execute") == 2

    asyncio.run(body())


def test_single_mode_end_to_end(harness):
    async def body():
        async with harness as h:
            single = Answer({
                "summary": "refunds fail since a release",
                "affected_services": ["payments"],
                "severity": "critical",
                "findings": [{"statement": "errors since 1.0.1", "evidence_ids": ["E1"]}],
                "hypotheses": [hypothesis(evidence=("E1",))],
                "plan": plan_answer(ROLLBACK).value,
            })  # fmt: skip
            world = World(h, {"single": [Tool(("what_changed", {})), Say(), single]}, mode="single",
                          responder_id="agent-single")  # fmt: skip
            orch, iid = await open_incident(world)
            await approve(orch, h)
            assert world.system.executed[0]["responder"] == "agent-single"
            assert (await h.store.incident(iid))["outcome"] == "resolved"

    asyncio.run(body())
