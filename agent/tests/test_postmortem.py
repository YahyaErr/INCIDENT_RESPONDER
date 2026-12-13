"""Part E: postmortem (timeline from events, narrative citations checked in code, one repair,
never blocks closing), escalation team from catalog/escalation.yaml, agent metrics, make graph."""

from __future__ import annotations

import asyncio

from fakes import NARRATIVE, Answer, FakeSystem, Say, hypothesis, staged_script
from prometheus_client import REGISTRY
from test_flows import World, approve, kinds, open_incident

from agent import metrics
from agent.graph_doc import document
from agent.postmortem import citations, narrative_problems
from agent.schemas import PostmortemOut


def narrative(**fields) -> Answer:
    return Answer(NARRATIVE | fields)


def sample(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, {"service": metrics.label(), **labels}) or 0.0


def test_citations_are_parsed_and_checked():
    assert citations("a [E3] b [#12] c [E4, #5] [not one] [E] [#x]") == ["E3", "#12", "E4", "#5"]
    out = PostmortemOut.model_validate(
        NARRATIVE | {"summary": "x [E9] [#99]", "impact": "no citation"}
    )
    found = narrative_problems(out, evidence={"E1"}, seqs={1, 2})
    assert "impact cites nothing" in found[0]
    assert "E9" in found[1] and "#99" in found[1]


def test_resolved_incident_gets_a_cited_postmortem(harness):
    async def body():
        async with harness as h:
            script = staged_script(
                postmortem=[
                    narrative(
                        title="Refund errors after a payments release",
                        summary="Refunds failed after a release [E2]; a rollback fixed it [#1].",
                        root_cause="The release reads a missing column [E3].",
                    )
                ]
            )
            world = World(h, script)
            orch, iid = await open_incident(world)
            await approve(orch, h)
            [pm] = await kinds(h, iid, "postmortem_written")
            assert pm["narrative_error"] is None and pm["outcome"] == "resolved"
            md = pm["markdown"]
            assert md.startswith("# Postmortem: Refund errors after a payments release")
            assert "| Outcome | resolved |" in md and "| Time to recover |" in md
            assert "## Timeline" in md and "rollback service=payments tag=1.0.0: done" in md
            assert "alert HighErrorRate firing on payments" in md
            assert "## Evidence cited" in md and "**E2** what_changed" in md
            assert "postmortem@v1" in md  # prompt versions in the agent-run section
            # the case file had the hypotheses and the numbered timeline
            assert "HighErrorRate service=payments" in world.llm.seen["triage"][0][1].content
            prompt = world.llm.seen["postmortem"][-1][1].content
            assert "Current hypotheses" in prompt and "[#1]" in prompt
            assert (await h.store.incident(iid))["status"] == "closed"

    asyncio.run(body())


def test_invented_citation_is_repaired(harness):
    async def body():
        async with harness as h:
            bad = narrative(summary="It broke [E99].")
            world = World(h, staged_script(postmortem=[bad, narrative()]))
            orch, iid = await open_incident(world)
            await approve(orch, h)
            [err] = [e for e in await kinds(h, iid, "validation_error")
                     if e["stage"] == "postmortem"]  # fmt: skip
            assert "E99" in err["problems"][0]
            [pm] = await kinds(h, iid, "postmortem_written")
            assert pm["narrative"]["summary"] == NARRATIVE["summary"]

    asyncio.run(body())


def test_bad_narrative_twice_still_writes_the_report_and_closes(harness):
    async def body():
        async with harness as h:
            bad = narrative(root_cause="no citations here")
            world = World(h, staged_script(postmortem=[bad, bad]))
            orch, iid = await open_incident(world)
            await approve(orch, h)
            [pm] = await kinds(h, iid, "postmortem_written")
            assert pm["narrative"] is None
            assert "invalid narrative after one repair" in pm["narrative_error"]
            assert "(no narrative:" in pm["markdown"] and "## Timeline" in pm["markdown"]
            inc = await h.store.incident(iid)
            assert inc["status"] == "closed" and inc["outcome"] == "resolved"

    asyncio.run(body())


def test_escalation_goes_to_the_owner_of_the_root_cause(harness):
    async def body():
        async with harness as h:
            db = hypothesis(service="postgres", category="lock-contention", evidence=("E2",))
            script = staged_script(root_cause=[Say(), Answer({"hypotheses": [db]})])
            world = World(h, script)
            orch, iid = await open_incident(world)
            [p] = await h.store.proposals("pending")
            await orch.decide(p["id"], {"decision": "reject", "approver": "b", "reason": "no"})
            await orch.drain()
            [esc] = await kinds(h, iid, "escalated")
            assert esc["team"] == "on-call-db"
            assert esc["because"] == "root cause hypothesis postgres"
            assert esc["escalate_when"] and esc["hypotheses"][0]["service"] == "postgres"
            [pm] = await kinds(h, iid, "postmortem_written")
            assert "| Escalated to | on-call-db" in pm["markdown"]

    asyncio.run(body())


def test_escalation_without_a_hypothesis_uses_the_alerting_service(harness):
    async def body():
        async with harness as h:
            world = World(h, {"triage": [Say(), Answer("not json")] * 2})
            orch, iid = await open_incident(world)
            [esc] = await kinds(h, iid, "escalated")
            assert esc["team"] == "team-payments"
            assert esc["because"] == "alerting service payments"

    asyncio.run(body())


def test_metrics_count_incidents_stages_and_open_incidents(harness):
    async def body():
        async with harness as h:
            before = sample("agent_incidents_total", outcome="resolved")
            stages = sample("agent_stage_duration_seconds_count", stage="verify")
            world = World(h, staged_script(), system=FakeSystem(fixes={"rollback": {"errors": 0}}))
            orch, iid = await open_incident(world)
            assert sample("agent_open_incidents") == 1
            await approve(orch, h)
            assert sample("agent_open_incidents") == 0
            assert sample("agent_incidents_total", outcome="resolved") == before + 1
            assert sample("agent_stage_duration_seconds_count", stage="verify") == stages + 1
            assert sample("agent_llm_tokens_total", stage="postmortem", kind="output") > 0
            assert sample("agent_tool_calls_total", tool="what_changed", result="ok") > 0

    asyncio.run(body())


def test_graph_document_has_both_modes_and_every_node():
    doc = document()
    assert doc.count("```mermaid") == 2
    for node in ("triage", "confirm", "guard", "await_approval", "verify", "postmortem", "single"):
        assert f"\t{node}(" in doc
    assert "-.->" in doc and "-->" not in doc.replace("-.->", "")  # all edges conditional
