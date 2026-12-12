"""The orchestrator and graph end to end on Postgres, with scripted stages (no model).

Covers: happy path through approval, human rejection, approval timeout, correlation and the
queue, and a restart while waiting for approval (resume from the checkpointer).
"""

import asyncio
from datetime import UTC, datetime, timedelta

from agent.alerts import parse_webhook
from agent.graph import build_graph
from agent.nodes import assemble
from agent.orchestrator import DecisionError, Orchestrator, Settings

T0 = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
ACTION = {"action": "rollback", "params": {"service": "payments", "tag": "1.0.0"}}
TOKEN = "header.payload.signature"


def webhook(name="HighErrorRate", service="payments", severity="critical", status="firing",
            starts=T0, fingerprint=None):  # fmt: skip
    return parse_webhook({"alerts": [{
        "status": status,
        "labels": {"alertname": name, "service": service, "severity": severity},
        "annotations": {"summary": f"{name} on {service}"},
        "startsAt": starts.isoformat().replace("+00:00", "Z"),
        "fingerprint": fingerprint or f"{name}-{service}",
    }]})  # fmt: skip


def scripted(**overrides):
    """Stage nodes that succeed; override any node with a function."""

    async def triage(s):
        return {"triage": {"severity": "critical", "affected_services": ["payments"]}}

    async def investigate(s):
        return {
            "evidence": {"E1": "5xx on /refund"},
            "findings": [{"text": "x", "evidence": ["E1"]}],
        }

    async def root_cause(s):
        return {"hypotheses": [{"service": "payments", "confidence": 0.9}]}

    async def confirm(s):
        return {"confirm_rounds": s.get("confirm_rounds", 0) + 1}

    async def plan(s):
        return {"plan": {"outcome": "resolve", "actions": [ACTION]}}

    async def guard(s):
        return {"guard_reason": None}

    async def execute(s):
        assert s["tokens"] == [TOKEN]
        return {
            "execution": [{"action": "rollback", "ok": True}],
            "tokens": [],
            "fix_attempts": s.get("fix_attempts", 0) + 1,
        }

    async def verify(s):
        return {
            "verification": {
                "recovered": True,
                "resolved_at": (T0 + timedelta(minutes=9)).isoformat(),
            }
        }

    nodes = dict(triage=triage, investigate=investigate, root_cause=root_cause, confirm=confirm,
                 plan=plan, guard=guard, execute=execute, verify=verify)  # fmt: skip
    nodes.update(overrides)
    return nodes


async def make_orch(h, nodes=None, clock=lambda: T0 + timedelta(minutes=2), **settings):
    saver = await h.saver()
    graph = build_graph(
        assemble(h.store, "staged", scripted() if nodes is None else nodes), "staged"
    )
    return Orchestrator(h.store, graph.compile(checkpointer=saver), Settings(**settings), clock)


async def types(h, incident_id):
    return [e["type"] for e in await h.store.events(incident_id)]


def test_happy_path_waits_for_approval_then_executes_and_closes(harness):
    async def body():
        async with harness as h:
            orch = await make_orch(h)
            [res] = await orch.receive(webhook())
            assert res["action"] == "opened"
            iid = res["incident_id"]
            await orch.drain()
            assert (await h.store.incident(iid))["status"] == "awaiting_approval"
            [p] = await h.store.proposals("pending")
            assert p["id"] == f"{iid}-p1" and p["actions"] == [ACTION]

            try:
                await orch.decide(
                    p["id"], {"decision": "approve", "approver": "alice", "tokens": []}
                )
                raise AssertionError("approve without tokens must fail")
            except DecisionError as exc:
                assert exc.status == 422
            await orch.decide(
                p["id"], {"decision": "approve", "approver": "alice", "tokens": [TOKEN]}
            )
            await orch.drain()

            inc = await h.store.incident(iid)
            assert inc["status"] == "closed" and inc["outcome"] == "resolved"
            assert inc["resolved_at"] == T0 + timedelta(minutes=9)
            ev = await types(h, iid)
            assert ev[:2] == ["alert_received", "incident_started"]
            assert ev.index("proposal_created") < ev.index("approval_decision")
            assert ev[-3:] == ["postmortem_written", "stage_output", "closed"]
            decision = [e for e in await h.store.events(iid) if e["type"] == "approval_decision"]
            assert decision[0]["payload"]["tokens"] == 1  # count only, never the token itself
            assert TOKEN not in str(await h.store.events(iid))

    asyncio.run(body())


def test_human_rejection_escalates(harness):
    async def body():
        async with harness as h:
            orch = await make_orch(h)
            [res] = await orch.receive(webhook())
            await orch.drain()
            [p] = await h.store.proposals("pending")
            try:
                await orch.decide(p["id"], {"decision": "reject", "approver": "alice"})
                raise AssertionError("a rejection needs a reason")
            except DecisionError as exc:
                assert exc.status == 422
            await orch.decide(
                p["id"], {"decision": "reject", "approver": "alice", "reason": "wrong service"}
            )
            await orch.drain()
            inc = await h.store.incident(res["incident_id"])
            assert inc["outcome"] == "escalated"
            [esc] = await h.store.events(res["incident_id"], ["escalated"])
            assert esc["payload"]["reason"] == "proposal reject: wrong service"
            assert "execute" not in str(await h.store.events(res["incident_id"], ["stage_started"]))

    asyncio.run(body())


def test_approval_timeout_escalates(harness):
    async def body():
        async with harness as h:
            now = {"t": T0}
            orch = await make_orch(h, clock=lambda: now["t"], approval_timeout_min=15)
            [res] = await orch.receive(webhook())
            await orch.drain()
            assert await orch.expire_proposals() == []
            now["t"] = datetime.now(UTC) + timedelta(minutes=16)
            [pid] = await orch.expire_proposals()
            await orch.drain()
            assert (await h.store.proposal(pid))["status"] == "timeout"
            [esc] = await h.store.events(res["incident_id"], ["escalated"])
            assert esc["payload"]["reason"].startswith("proposal timeout: no decision within 15")

    asyncio.run(body())


def test_correlation_attaches_and_queues(harness):
    async def body():
        async with harness as h:
            orch = await make_orch(h)
            [first] = await orch.receive(webhook())
            iid = first["incident_id"]
            # Same service: attached, and an earlier startsAt moves t0.
            [same] = await orch.receive(webhook("HighLatencyP95", starts=T0 - timedelta(minutes=1)))
            assert same == {**same, "action": "attached", "incident_id": iid}
            assert (await h.store.incident(iid))["t0"] == T0 - timedelta(minutes=1)
            # Repeated notification of the same alert: duplicate.
            [dup] = await orch.receive(webhook())
            assert dup["action"] == "duplicate"
            # info alert for an unrelated service: ignored; for the incident's service: attached.
            [info] = await orch.receive(webhook("ServiceRestarted", "redis", "info"))
            assert info["action"].startswith("ignored")
            # Another service while one incident is open: queued.
            [other] = await orch.receive(webhook("RedisDown", "redis"))
            assert other["action"] == "queued"
            assert "incident_queued" in await types(h, other["incident_id"])
            # Resolved notification recorded on the right incident.
            [resolved] = await orch.receive(webhook(status="resolved"))
            assert resolved["action"] == "resolved" and resolved["incident_id"] == iid

            # Close the first incident (reject): the queued one starts.
            await orch.drain()
            [p] = await h.store.proposals("pending")
            await orch.decide(p["id"], {"decision": "reject", "approver": "a", "reason": "drill"})
            await orch.drain()
            assert (await h.store.incident(iid))["status"] == "closed"
            ev = await types(h, other["incident_id"])
            assert "incident_started" in ev
            assert (await h.store.incident(other["incident_id"]))["status"] == "awaiting_approval"

    asyncio.run(body())


def test_restart_while_waiting_for_approval_resumes_from_the_checkpoint(harness):
    async def body():
        async with harness as h:
            calls = {"triage": 0}
            base = scripted()

            async def counting_triage(s):
                calls["triage"] += 1
                return await base["triage"](s)

            nodes = scripted(triage=counting_triage)
            first = await make_orch(h, nodes)
            [res] = await first.receive(webhook())
            await first.drain()
            del first  # the orchestrator "dies" here; its checkpoint is in Postgres

            second = await make_orch(h, nodes)  # new process: new pools, same database
            assert await second.recover() == [res["incident_id"]]
            [p] = await h.store.proposals("pending")
            await second.decide(
                p["id"], {"decision": "approve", "approver": "a", "tokens": [TOKEN]}
            )
            await second.drain()
            assert (await h.store.incident(res["incident_id"]))["outcome"] == "resolved"
            assert calls["triage"] == 1  # nothing before the pause ran again

    asyncio.run(body())


def test_restart_mid_graph_continues_from_the_last_node(harness):
    async def body():
        async with harness as h:
            crash = {"once": True}
            base = scripted()

            async def flaky_plan(s):
                if crash["once"]:
                    crash["once"] = False
                    raise RuntimeError("process killed")
                return await base["plan"](s)

            first = await make_orch(h, scripted(plan=flaky_plan))
            [res] = await first.receive(webhook())
            await first.drain()
            assert "error" in await types(h, res["incident_id"])

            second = await make_orch(h, scripted(plan=flaky_plan))
            await second.recover()
            await second.drain()
            ev = await types(h, res["incident_id"])
            assert "resumed" in ev
            assert (await h.store.incident(res["incident_id"]))["status"] == "awaiting_approval"
            started = [
                e["payload"]["stage"]
                for e in await h.store.events(res["incident_id"], ["stage_started"])
            ]
            assert started.count("triage") == 1 and started.count("plan") == 2

    asyncio.run(body())


def test_placeholder_stages_escalate_safely(harness):
    """Part A runtime: no model yet, so triage fails and the incident escalates and closes."""

    async def body():
        async with harness as h:
            orch = await make_orch(h, nodes={})
            [res] = await orch.receive(webhook())
            await orch.drain()
            inc = await h.store.incident(res["incident_id"])
            assert inc["status"] == "closed" and inc["outcome"] == "escalated"
            [esc] = await h.store.events(res["incident_id"], ["escalated"])
            assert esc["payload"]["reason"] == "stage failed: triage: not implemented yet"

    asyncio.run(body())
