"""Routing functions and the graph's shape: pure code, no database."""

from langgraph.graph import END

from agent import routing as r
from agent.graph import build_graph, node_names


def test_root_cause_routes_to_confirm_only_on_a_small_gap_and_at_most_twice():
    close = [{"confidence": 0.6}, {"confidence": 0.5}]
    clear = [{"confidence": 0.9}, {"confidence": 0.5}]
    assert r.after_root_cause({"hypotheses": close, "confirm_rounds": 0}) == "confirm"
    assert r.after_root_cause({"hypotheses": close, "confirm_rounds": 1}) == "confirm"
    assert r.after_root_cause({"hypotheses": close, "confirm_rounds": 2}) == "plan"
    assert r.after_root_cause({"hypotheses": clear, "confirm_rounds": 0}) == "plan"
    assert r.after_root_cause({"hypotheses": [{"confidence": 0.3}]}) == "plan"
    assert r.after_root_cause({"hypotheses": []}) == "escalate"
    assert r.after_root_cause({"hypotheses": clear, "stage_error": "max steps"}) == "escalate"


def test_plan_escalate_only_or_no_actions_goes_to_escalate():
    assert r.plan_ready({"plan": {"outcome": "resolve", "actions": [{"action": "restart"}]}}) == (
        "guard"
    )
    assert r.plan_ready({"plan": {"outcome": "escalate_only", "actions": []}}) == "escalate"
    assert r.plan_ready({"plan": {"outcome": "resolve", "actions": []}}) == "escalate"
    assert r.plan_ready({}) == "escalate"


def test_guard_retries_twice_then_escalates():
    routes = r.routes_for("staged")
    assert routes.after_guard({"guard_reason": None}) == "await_approval"
    assert routes.after_guard({"guard_reason": "x", "guard_retries": 1}) == "plan"
    assert routes.after_guard({"guard_reason": "x", "guard_retries": 2}) == "plan"
    assert routes.after_guard({"guard_reason": "x", "guard_retries": 3}) == "escalate"
    assert r.routes_for("single").after_guard({"guard_reason": "x", "guard_retries": 1}) == (
        "single"
    )


def test_verify_routing():
    routes = r.routes_for("staged")
    resolve = {"plan": {"outcome": "resolve"}}
    mitigate = {"plan": {"outcome": "mitigate_and_escalate"}}
    ok = {"verification": {"recovered": True}}
    bad = {"verification": {"recovered": False}}
    assert routes.after_verify({**resolve, **ok}) == "postmortem"
    assert routes.after_verify({**mitigate, **ok}) == "escalate"
    assert routes.after_verify({**resolve, **bad, "fix_attempts": 1}) == "root_cause"
    assert routes.after_verify({**resolve, **bad, "fix_attempts": 2}) == "escalate"
    assert r.routes_for("single").after_verify({**resolve, **bad, "fix_attempts": 1}) == "single"


def test_approval_and_execution_routing():
    assert r.after_approval({"decision": {"decision": "approve"}}) == "execute"
    assert r.after_approval({"decision": {"decision": "reject"}}) == "escalate"
    assert r.after_approval({"decision": {"decision": "timeout"}}) == "escalate"
    assert r.after_execute({"execution": [{"ok": True}, {"ok": True}]}) == "verify"
    assert r.after_execute({"execution": [{"ok": True}, {"ok": False}]}) == "escalate"
    assert r.after_execute({"execution": []}) == "escalate"
    assert r.after_postmortem({}) == END


async def _noop(state):
    return {}


def _edges(mode: str) -> set[tuple[str, str]]:
    graph = build_graph({n: _noop for n in node_names(mode)}, mode).compile().get_graph()
    return {(e.source, e.target) for e in graph.edges}


def test_staged_graph_has_exactly_the_intended_edges():
    expected = {
        ("__start__", "triage"),
        ("triage", "investigate"), ("triage", "escalate"),
        ("investigate", "root_cause"), ("investigate", "escalate"),
        ("root_cause", "confirm"), ("root_cause", "plan"), ("root_cause", "escalate"),
        ("confirm", "root_cause"), ("confirm", "escalate"),
        ("plan", "guard"), ("plan", "escalate"),
        ("guard", "await_approval"), ("guard", "plan"), ("guard", "escalate"),
        ("await_approval", "execute"), ("await_approval", "escalate"),
        ("execute", "verify"), ("execute", "escalate"),
        ("verify", "postmortem"), ("verify", "escalate"), ("verify", "root_cause"),
        ("escalate", "postmortem"),
        ("postmortem", "__end__"),
    }  # fmt: skip
    assert _edges("staged") == expected


def test_single_graph_replaces_the_stages_with_one_node():
    edges = _edges("single")
    assert ("__start__", "single") in edges
    assert ("guard", "single") in edges and ("verify", "single") in edges
    assert not any("triage" in e or "plan" in e for e in edges)
