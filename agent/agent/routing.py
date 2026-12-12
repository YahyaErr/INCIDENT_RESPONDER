"""Every transition of the incident graph: plain functions of the state. The model never picks the
next node; it only fills in the state these functions read.

staged: triage -> investigate -> root_cause [-> confirm -> root_cause] -> plan -> guard
        -> await_approval -> execute -> verify -> postmortem   (escalate on any failure)
single: single -> guard -> ... (same from guard on; "back to planning" means back to single)
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from langgraph.graph import END

from agent.state import State

MAX_CONFIRM_ROUNDS = 2
CONFIDENCE_GAP = 0.2  # top two hypotheses closer than this -> confirm round
MAX_GUARD_RETRIES = 2  # refused plans sent back to planning; the next refusal escalates
MAX_FIX_ATTEMPTS = 2  # executed fixes that did not verify; then escalate

STAGED = ("triage", "investigate", "root_cause", "confirm", "plan")
SHARED = ("guard", "await_approval", "execute", "verify", "escalate", "postmortem")


def confidence_gap_small(hypotheses: list[dict]) -> bool:
    confidences = sorted((float(h.get("confidence", 0)) for h in hypotheses), reverse=True)
    return len(confidences) >= 2 and confidences[0] - confidences[1] < CONFIDENCE_GAP


def failed(state: State) -> bool:
    return bool(state.get("stage_error"))


def after_triage(state: State) -> str:
    return "escalate" if failed(state) else "investigate"


def after_investigate(state: State) -> str:
    return "escalate" if failed(state) else "root_cause"


def after_root_cause(state: State) -> str:
    if failed(state) or not state.get("hypotheses"):
        return "escalate"
    hypotheses = state["hypotheses"]
    if confidence_gap_small(hypotheses) and state.get("confirm_rounds", 0) < MAX_CONFIRM_ROUNDS:
        return "confirm"
    return "plan"


def after_confirm(state: State) -> str:
    return "escalate" if failed(state) else "root_cause"


def plan_ready(state: State) -> str:
    """After plan (staged) or single: actions go to the guard; escalate_only goes to escalate."""
    plan = state.get("plan") or {}
    if failed(state) or not plan:
        return "escalate"
    if plan.get("outcome") == "escalate_only" or not plan.get("actions"):
        return "escalate"
    return "guard"


@dataclass(frozen=True)
class Routes:
    """The routing functions whose target depends on the mode (where planning happens)."""

    planner: str  # "plan" (staged) or "single"
    diagnoser: str  # "root_cause" (staged) or "single": where a failed fix goes back to

    def after_guard(self, state: State) -> str:
        if state.get("guard_reason") is None:
            return "await_approval"
        if state.get("guard_retries", 0) <= MAX_GUARD_RETRIES:
            return self.planner
        return "escalate"

    def after_verify(self, state: State) -> str:
        verification = state.get("verification") or {}
        outcome = (state.get("plan") or {}).get("outcome")
        if verification.get("recovered"):
            return "postmortem" if outcome == "resolve" else "escalate"
        if state.get("fix_attempts", 0) < MAX_FIX_ATTEMPTS:
            return self.diagnoser
        return "escalate"


def after_approval(state: State) -> str:
    return "execute" if (state.get("decision") or {}).get("decision") == "approve" else "escalate"


def after_execute(state: State) -> str:
    results = state.get("execution") or []
    return "verify" if results and all(r.get("ok") for r in results) else "escalate"


def routes_for(mode: str) -> Routes:
    if mode == "single":
        return Routes(planner="single", diagnoser="single")
    return Routes(planner="plan", diagnoser="root_cause")


def after_escalate(state: State) -> str:
    return "postmortem"


def after_postmortem(state: State) -> str:
    return END


def first_node(mode: str) -> str:
    return "single" if mode == "single" else "triage"


# The graph is built from this table (graph.py), so `make graph` shows exactly these edges.
def edges(mode: str) -> dict[str, tuple[Callable[[State], str], list[str]]]:
    r = routes_for(mode)
    shared: dict[str, tuple[Callable[[State], str], list[str]]] = {
        "guard": (r.after_guard, ["await_approval", r.planner, "escalate"]),
        "await_approval": (after_approval, ["execute", "escalate"]),
        "execute": (after_execute, ["verify", "escalate"]),
        "verify": (r.after_verify, ["postmortem", "escalate", r.diagnoser]),
        "escalate": (after_escalate, ["postmortem"]),
        "postmortem": (after_postmortem, [END]),
    }
    if mode == "single":
        return {"single": (plan_ready, ["guard", "escalate"]), **shared}
    return {
        "triage": (after_triage, ["investigate", "escalate"]),
        "investigate": (after_investigate, ["root_cause", "escalate"]),
        "root_cause": (after_root_cause, ["confirm", "plan", "escalate"]),
        "confirm": (after_confirm, ["root_cause", "escalate"]),
        "plan": (plan_ready, ["guard", "escalate"]),
        **shared,
    }
