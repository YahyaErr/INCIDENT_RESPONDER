"""Graph nodes that are plain code, plus the wiring that records node-level events.

await_approval and escalate live here; with `deps`, the LLM stages (stages.py), guard, execute,
verify and postmortem come from their modules. Without deps (tests of the graph alone) every
stage is a placeholder that fails with a clear reason, so an incident goes safely to escalate.
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from langgraph.types import interrupt

from agent import metrics
from agent.execute import execute_node
from agent.graph import NodeFn, node_names
from agent.guard import guard_node
from agent.postmortem import outcome_of, postmortem_node
from agent.routing import MAX_FIX_ATTEMPTS, MAX_GUARD_RETRIES
from agent.stages import LLM_STAGES, Deps, stage_node
from agent.state import State
from agent.store import Store
from agent.tools.catalog import escalation_for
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


def load_escalation(catalog_dir: Path) -> dict[str, Any]:
    path = catalog_dir / "escalation.yaml"
    try:
        return yaml.safe_load(path.read_text()) or {}
    except OSError:
        return {}


def vendor_for(esc: dict[str, Any], service: str | None) -> dict[str, Any] | None:
    for name, spec in (esc.get("vendors") or {}).items():
        if spec.get("service") == service:
            return {
                "team": spec.get("owner_contact") or "platform",
                "vendor": name,
                "escalate_when": list(spec.get("escalate_when") or []),
            }
    return None


class CodeNodes:
    """Nodes without a model. `store` records the incident's events."""

    def __init__(self, store: Store, catalog_dir: Path | None = None) -> None:
        self.store = store
        self.catalog_dir = catalog_dir or Path(os.environ.get("CATALOG_DIR", "/catalog"))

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
        target = self.escalation_target(state)
        hypotheses = state.get("hypotheses") or []
        payload = {
            "reason": reason,
            "team": target["team"],
            "because": target["because"],
            "escalate_when": target["escalate_when"],
            "summary": (state.get("triage") or {}).get("summary"),
            "hypotheses": hypotheses,
            "actions_tried": [
                {"action": r.get("action"), "params": r.get("params"), "ok": r.get("ok")}
                for r in state.get("execution") or []
            ],
            "verification": state.get("verification"),
        }
        await self.store.append(state["incident_id"], "escalated", payload)
        return {"escalation_reason": reason, "outcome": outcome, "escalated_to": target["team"]}

    def escalation_target(self, state: State) -> dict[str, Any]:
        """The owning team from catalog/escalation.yaml (code, not the model): the service of the
        top hypothesis, else the first affected service, else the first alert's service."""
        esc = load_escalation(self.catalog_dir)
        hypotheses = state.get("hypotheses") or []
        candidates = [(h.get("service"), "root cause hypothesis") for h in hypotheses[:1]]
        candidates += [
            (s, "affected service")
            for s in (state.get("triage") or {}).get("affected_services") or []
        ]
        candidates += [(a.get("service"), "alerting service") for a in state.get("alerts") or []]
        for service, why in candidates:
            found = escalation_for(esc, service) if service else None
            if found:
                team, when = found
                return {"team": team, "because": f"{why} {service}", "escalate_when": when}
            vendor = vendor_for(esc, service)
            if vendor:
                return vendor | {"because": f"{why} {service} (external vendor)"}
        return {"team": "platform", "because": "no owner found", "escalate_when": []}

    async def postmortem(self, state: State) -> dict[str, Any]:
        """Without a model (tests with scripted stages): the outcome only."""
        outcome = outcome_of(state)
        await self.store.append(state["incident_id"], "postmortem_written", {"outcome": outcome})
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
        started = time.monotonic()
        try:
            update = await fn(state)
        finally:
            metrics.STAGE_DURATION.labels(metrics.label(), name).observe(time.monotonic() - started)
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
    code = CodeNodes(store, deps.catalog_dir if deps else None)
    nodes: dict[str, NodeFn] = {n: placeholder(n) for n in node_names(mode)}
    nodes.update(escalate=code.escalate, postmortem=code.postmortem)
    if deps is not None:
        nodes.update({n: stage_node(n, deps) for n in node_names(mode) if n in LLM_STAGES})
        nodes.update(guard=guard_node(deps), execute=execute_node(deps), verify=verify_node(deps))
        nodes.update(postmortem=postmortem_node(deps))
    nodes.update(overrides or {})
    # await_approval records its own events (it re-runs on resume); every other node is wrapped.
    wrapped = {n: recorded(store, n, fn) for n, fn in nodes.items()}
    wrapped["await_approval"] = (overrides or {}).get("await_approval", code.await_approval)
    return wrapped
