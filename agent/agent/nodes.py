"""Graph nodes that are plain code, plus the wiring that records node-level events.

await_approval, escalate and postmortem record their events; the LLM stages (triage ... plan,
single) come from stages.py when `deps` is given. What is not built yet is a placeholder that
fails with a clear reason, so a real incident goes safely to escalate.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from langgraph.types import interrupt

from agent.execute import execute_node
from agent.graph import NodeFn, node_names
from agent.guard import guard_node
from agent.routing import MAX_FIX_ATTEMPTS, MAX_GUARD_RETRIES
from agent.stages import LLM_STAGES, Deps, stage_node
from agent.state import State
from agent.store import Store
from agent.verify import verify_node


def proposal_id(state: State) -> str:
    """One proposal per fix attempt; deterministic, so a resumed node finds the same row."""
    return f"{state['incident_id']}-p{state.get('fix_attempts', 0) + 1}"


def escalation_reason(state: State) -> str:
    """Why the graph stopped trying, from the state (code, not the model)."""
    plan = state.get("plan") or {}
    decision = (state.get("decision") or {}).get("decision")
    verification = state.get("verification") or {}
    if state.get("stage_error"):
        return f"stage failed: {state['stage_error']}"
    if not plan and not state.get("hypotheses"):
        return "no root cause hypothesis"
    if plan.get("outcome") == "escalate_only" or (plan and not plan.get("actions")):
        return "plan: escalate only"
    if state.get("guard_reason") and state.get("guard_retries", 0) > MAX_GUARD_RETRIES:
        return f"guard refused the plan {state['guard_retries']} times: {state['guard_reason']}"
    if decision in ("reject", "timeout"):
        why = (state.get("decision") or {}).get("reason") or ""
        return f"proposal {decision}" + (f": {why}" if why else "")
    failed = [r for r in state.get("execution") or [] if not r.get("ok")]
    if failed:
        return f"action failed: {failed[0].get('action')}: {failed[0].get('reason')}"
    if verification.get("recovered"):
        return "mitigated; follow-up needed by the owning team"
    if verification and state.get("fix_attempts", 0) >= MAX_FIX_ATTEMPTS:
        return f"not recovered after {state['fix_attempts']} fix attempts"
    return "unknown"


class CodeNodes:
    """Nodes without a model. `store` records the incident's events."""

    def __init__(self, store: Store) -> None:
        self.store = store

    async def await_approval(self, state: State) -> dict[str, Any]:
        iid = state["incident_id"]
        pid = proposal_id(state)
        actions = (state.get("plan") or {}).get("actions") or []
        # This node runs again from the top when the graph resumes: the insert is idempotent and
        # the event is written only by the run that created the proposal.
        if await self.store.create_proposal(pid, iid, actions):
            await self.store.append(
                iid, "proposal_created", {"proposal_id": pid, "actions": actions}
            )
            await self.store.update_incident(iid, status="awaiting_approval")
        answer = interrupt({"proposal_id": pid, "actions": actions})
        decision = {
            "decision": answer.get("decision"),
            "by": answer.get("by"),
            "reason": answer.get("reason"),
        }
        tokens = list(answer.get("tokens") or []) if decision["decision"] == "approve" else []
        await self.store.append(
            iid, "approval_decision", {"proposal_id": pid, **decision, "tokens": len(tokens)}
        )
        await self.store.update_incident(iid, status="open")
        return {"proposal_id": pid, "decision": decision, "tokens": tokens}

    async def escalate(self, state: State) -> dict[str, Any]:
        reason = escalation_reason(state)
        recovered = bool((state.get("verification") or {}).get("recovered"))
        outcome = "mitigated_and_escalated" if recovered else "escalated"
        payload = {
            "reason": reason,
            "hypotheses": state.get("hypotheses") or [],
            "actions_tried": [r.get("action") for r in state.get("execution") or []],
        }
        await self.store.append(state["incident_id"], "escalated", payload)
        return {"escalation_reason": reason, "outcome": outcome}

    async def postmortem(self, state: State) -> dict[str, Any]:
        verification = state.get("verification") or {}
        outcome = state.get("outcome") or (
            "resolved"
            if verification.get("recovered")
            and (state.get("plan") or {}).get("outcome") == "resolve"
            else "escalated"
        )
        # Part E: the LLM writes the narrative; the timeline comes from the events.
        await self.store.append(
            state["incident_id"], "postmortem_written", {"outcome": outcome, "placeholder": True}
        )
        return {"outcome": outcome}


def placeholder(name: str) -> NodeFn:
    async def node(state: State) -> dict[str, Any]:
        if name == "guard":
            return {"guard_reason": "guard not implemented yet", "guard_retries": 99}
        return {"stage_error": f"{name}: not implemented yet"}

    node.__name__ = name
    return node


def recorded(store: Store, name: str, fn: NodeFn) -> NodeFn:
    """Wrap a node so it records stage_started and stage_output (the keys it changed)."""

    async def node(state: State) -> dict[str, Any]:
        iid = state["incident_id"]
        await store.append(iid, "stage_started", {"stage": name})
        update = await fn(state)
        summary = {k: v for k, v in update.items() if k not in ("tokens", "evidence")}
        await store.append(iid, "stage_output", {"stage": name, "update": summary})
        return update

    node.__name__ = name
    return node


def assemble(
    store: Store,
    mode: str,
    overrides: Mapping[str, NodeFn] | None = None,
    deps: Deps | None = None,
) -> dict:
    """All nodes for `mode`: code nodes, the LLM stages (with deps), placeholders for what is
    not built yet, then overrides (tests)."""
    code = CodeNodes(store)
    nodes: dict[str, NodeFn] = {n: placeholder(n) for n in node_names(mode)}
    nodes.update(escalate=code.escalate, postmortem=code.postmortem)
    if deps is not None:
        nodes.update({n: stage_node(n, deps) for n in node_names(mode) if n in LLM_STAGES})
        nodes.update(guard=guard_node(deps), execute=execute_node(deps), verify=verify_node(deps))
    nodes.update(overrides or {})
    # await_approval records its own events (it re-runs on resume); every other node is wrapped.
    wrapped = {n: recorded(store, n, fn) for n, fn in nodes.items()}
    wrapped["await_approval"] = (overrides or {}).get("await_approval", code.await_approval)
    return wrapped
