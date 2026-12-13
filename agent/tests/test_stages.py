"""LLM stages with a scripted chat model, real tools against a fake read gateway, on Postgres.

Part C paths: staged run to a proposal, confirm round, step limit -> escalate, invented evidence
id refused, invalid output -> repair -> success, transient model errors retried, single mode.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

from fakes import (
    INVESTIGATE,
    ROLLBACK,
    TRIAGE,
    Answer,
    Fail,
    FakeLLM,
    FakeSystem,
    Say,
    Tool,
    TransientError,
    hypothesis,
    make_deps,
    plan_answer,
    staged_script,
)
from test_orchestrator import T0, webhook

from agent.config import StageLimits
from agent.graph import build_graph
from agent.nodes import assemble
from agent.orchestrator import Orchestrator, Settings


def after_plan():
    """Guard/execute/verify stand-ins (Part D builds the real ones)."""

    async def guard(s):
        return {"guard_reason": None}

    async def execute(s):
        return {"execution": [{"action": "rollback", "ok": True}], "tokens": [],
                "fix_attempts": s.get("fix_attempts", 0) + 1}  # fmt: skip

    async def verify(s):
        return {"verification": {"recovered": True}}

    return {"guard": guard, "execute": execute, "verify": verify}


async def start(h, llm, system=None, mode="staged", overrides=None, **config):
    system = system or FakeSystem()
    deps = make_deps(h.store, llm, system, **config)
    nodes = assemble(h.store, mode, {**after_plan(), **(overrides or {})}, deps=deps)
    graph = build_graph(nodes, mode).compile(checkpointer=await h.saver())
    orch = Orchestrator(h.store, graph, Settings(mode=mode), lambda: T0 + timedelta(minutes=2))
    [res] = await orch.receive(webhook())
    await orch.drain()
    return orch, res["incident_id"]


async def events(h, iid, *kinds):
    return await h.store.events(iid, list(kinds) or None)


async def state_of(orch, iid):
    return (await orch.graph.aget_state(orch.config(iid))).values


def test_staged_run_reaches_a_proposal_with_cited_evidence(harness):
    async def body():
        async with harness as h:
            llm = FakeLLM(staged_script())
            orch, iid = await start(h, llm)
            assert llm.remaining() == {}
            assert (await h.store.incident(iid))["status"] == "awaiting_approval"
            s = await state_of(orch, iid)
            assert sorted(s["evidence"]) == ["E1", "E2", "E3", "E4"]
            assert s["evidence"]["E4"]["tool"] == "check_action"
            assert s["hypotheses"][0]["service"] == "payments"
            assert s["plan"]["actions"] == [
                {"action": "rollback", "params": {"service": "payments", "tag": "1.0.0"},
                 "why": "roll back the release"}
            ]  # fmt: skip
            assert s["plan"]["hypothesis"]["category"] == "bad-deploy"
            [p] = await h.store.proposals("pending")
            assert p["actions"][0]["params"] == {"service": "payments", "tag": "1.0.0"}

            calls = await events(h, iid, "llm_call")
            assert {c["payload"]["stage"] for c in calls} == {
                "triage", "investigate", "root_cause", "plan"}  # fmt: skip
            first = calls[0]["payload"]
            assert first["prompt"] == "triage" and first["prompt_version"] >= 1
            assert first["model"] == "gemini-3.6-flash" and first["total_tokens"] == 120
            assert "latency_ms" in first and first["tool_calls"] == [
                "get_active_alerts",
                "what_changed",
            ]
            results = await events(h, iid, "tool_result")
            # parallel calls record in completion order; the ids are unique and contiguous
            ids = sorted(r["payload"]["evidence_id"] for r in results)
            assert ids == ["E1", "E2", "E3", "E4"]
            assert s["llm_tokens"] == 120 * len(calls)

            # the case file of a later stage carries the evidence, the model sees it
            plan_msgs = llm.seen["plan"][0]
            assert "[E3] top_error_signatures" in plan_msgs[1].content
            assert "<tool_output" not in plan_msgs[1].content  # summaries, not wrappers

    asyncio.run(body())


def test_dry_run_uses_the_incident_and_agent_id(harness):
    async def body():
        async with harness as h:
            system = FakeSystem()
            llm = FakeLLM(staged_script())
            _, iid = await start(h, llm, system)
            dry = [r for r in system.requests if r.url.path.startswith("/actions/")]
            assert len(dry) == 1 and dry[0].url.params["dry_run"] == "true"
            assert dry[0].headers["x-responder-id"] == "agent-staged"
            assert json.loads(dry[0].content)["incident_id"] == iid

    asyncio.run(body())


def test_close_hypotheses_run_a_confirm_round(harness):
    async def body():
        async with harness as h:
            close = Answer({"hypotheses": [hypothesis(confidence=0.6, evidence=("E2",)),
                                           hypothesis("mock-provider", "external-dependency",
                                                      0.5, ("E1",))]})  # fmt: skip
            sure = Answer({"hypotheses": [hypothesis(confidence=0.85, evidence=("E2", "E4")),
                                          hypothesis("mock-provider", "external-dependency",
                                                     0.2, ("E1",))]})  # fmt: skip
            script = staged_script(
                root_cause=[Say(), close, Say(), sure],
                confirm=[
                    Tool(("compare_windows", {"signal": "dependency_error_ratio"})),
                    Say(),
                    Answer(
                        {
                            "checks": [
                                {
                                    "question": "provider errors up?",
                                    "result": "no change",
                                    "evidence_ids": ["E4"],
                                }
                            ]
                        }
                    ),
                ],  # fmt: skip
                plan=[Say(), plan_answer(ROLLBACK, evidence=("E4",))],
            )
            llm = FakeLLM(script)
            orch, iid = await start(h, llm)
            assert llm.remaining() == {}
            s = await state_of(orch, iid)
            assert s["confirm_rounds"] == 1
            assert s["confirmations"][0]["evidence_ids"] == ["E4"]
            assert [hyp["confidence"] for hyp in s["hypotheses"]] == [0.85, 0.2]
            stages = [e["payload"]["stage"] for e in await events(h, iid, "stage_started")]
            assert stages == ["triage", "investigate", "root_cause", "confirm", "root_cause",
                              "plan", "guard"]  # fmt: skip
            # the second root cause round saw the discriminating checks
            assert "Discriminating checks done" in llm.seen["root_cause"][-1][1].content

    asyncio.run(body())


def test_step_limit_escalates(harness):
    async def body():
        async with harness as h:
            loop = [Tool(("db_locks", {})) for _ in range(10)]
            llm = FakeLLM(staged_script(investigate=loop))
            orch, iid = await start(h, llm, limits={"investigate": StageLimits(3, 600, 100_000)})
            inc = await h.store.incident(iid)
            assert inc["status"] == "closed" and inc["outcome"] == "escalated"
            [esc] = await events(h, iid, "escalated")
            assert esc["payload"]["reason"] == "stage failed: investigate: step limit (3) reached"
            steps = [c for c in await events(h, iid, "llm_call")
                     if c["payload"]["stage"] == "investigate"]  # fmt: skip
            assert len(steps) == 3
            # the last step was told not to call tools
            assert "last step" in llm.seen["investigate"][2][-1].content

    asyncio.run(body())


def test_invented_evidence_id_is_refused(harness):
    async def body():
        async with harness as h:
            invented = Answer({"hypotheses": [hypothesis(evidence=("E2", "E99"))]})
            llm = FakeLLM(staged_script(root_cause=[Say(), invented, invented]))
            orch, iid = await start(h, llm)
            errors = await events(h, iid, "validation_error")
            assert len(errors) == 2
            assert "E99" in errors[0]["payload"]["problems"][0]
            [esc] = await events(h, iid, "escalated")
            assert "root_cause: invalid answer after one repair" in esc["payload"]["reason"]
            assert "E99" in esc["payload"]["reason"]
            assert (await h.store.incident(iid))["outcome"] == "escalated"
            # the repair request told the model what was wrong
            repair = llm.seen["root_cause"][-1][-1].content
            assert "E99" in repair and "do not exist" in repair

    asyncio.run(body())


def test_invalid_output_is_repaired(harness):
    async def body():
        async with harness as h:
            llm = FakeLLM(staged_script(plan=[
                Say(),
                Answer("this is not JSON"),
                plan_answer(ROLLBACK, evidence=("E2",)),
            ]))  # fmt: skip
            orch, iid = await start(h, llm)
            [err] = await events(h, iid, "validation_error")
            assert (
                err["payload"]["stage"] == "plan"
                and "not valid JSON" in err["payload"]["problems"][0]
            )
            assert (await h.store.incident(iid))["status"] == "awaiting_approval"

    asyncio.run(body())


def test_plan_with_incomplete_action_is_repaired(harness):
    async def body():
        async with harness as h:
            llm = FakeLLM(staged_script(plan=[
                Say(),
                plan_answer({"action": "rollback", "service": "payments"}, evidence=("E2",)),
                plan_answer(ROLLBACK, evidence=("E2",)),
            ]))  # fmt: skip
            orch, iid = await start(h, llm)
            [err] = await events(h, iid, "validation_error")
            assert err["payload"]["problems"] == ["action 1: rollback needs tag"]
            s = await state_of(orch, iid)
            assert s["plan"]["actions"][0]["params"]["tag"] == "1.0.0"

    asyncio.run(body())


def test_transient_model_errors_are_retried_and_recorded(harness):
    async def body():
        async with harness as h:
            script = staged_script()
            script["triage"] = [Fail(TransientError("503 UNAVAILABLE")), *script["triage"]]
            llm = FakeLLM(script)
            orch, iid = await start(h, llm)
            calls = [c["payload"] for c in await events(h, iid, "llm_call")]
            assert calls[0]["attempt"] == 1 and "TransientError" in calls[0]["error"]
            assert calls[1]["attempt"] == 2 and "error" not in calls[1]
            assert (await h.store.incident(iid))["status"] == "awaiting_approval"

    asyncio.run(body())


def test_permanent_model_error_fails_the_stage(harness):
    async def body():
        async with harness as h:

            class GoogleInvalidRequestError(Exception):
                pass

            llm = FakeLLM(staged_script(triage=[Fail(GoogleInvalidRequestError("400 bad"))]))
            orch, iid = await start(h, llm)
            calls = [c["payload"] for c in await events(h, iid, "llm_call")]
            calls = [c for c in calls if c["stage"] == "triage"]
            assert len(calls) == 1
            [esc] = await events(h, iid, "escalated")
            assert "triage: model call failed" in esc["payload"]["reason"]

    asyncio.run(body())


def test_single_mode_does_it_in_one_stage(harness):
    async def body():
        async with harness as h:
            single = Answer({
                "summary": "payments refunds fail since a deploy",
                "affected_services": ["payments"],
                "severity": "critical",
                "findings": [{"statement": "errors since 1.0.1", "evidence_ids": ["E1"]}],
                "hypotheses": [hypothesis(evidence=("E1",))],
                "plan": plan_answer(ROLLBACK).value,
            })  # fmt: skip
            llm = FakeLLM({"single": [Tool(("what_changed", {})), Say(), single]})
            orch, iid = await start(h, llm, mode="single", responder_id="agent-single")
            s = await state_of(orch, iid)
            assert s["triage"]["severity"] == "critical"
            assert s["plan"]["actions"][0]["action"] == "rollback"
            [p] = await h.store.proposals("pending")
            assert p["incident_id"] == iid
            stages = [e["payload"]["stage"] for e in await events(h, iid, "stage_started")]
            assert stages == ["single", "guard"]

    asyncio.run(body())


def test_triage_and_investigate_outputs_land_in_the_state(harness):
    async def body():
        async with harness as h:
            llm = FakeLLM(staged_script())
            orch, iid = await start(h, llm)
            s = await state_of(orch, iid)
            assert s["triage"] == TRIAGE.value | {"symptoms": TRIAGE.value["symptoms"]}
            assert s["investigation"]["findings"] == INVESTIGATE.value["findings"]
            assert s["stage_error"] is None

    asyncio.run(body())
