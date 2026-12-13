"""What each LLM stage must answer (structured output), and the checks code makes on it.

Pydantic validates the shape; `problems()` adds what a schema cannot say: cited evidence ids must
exist, hypotheses must cite support, planned actions must convert to executor parameters. Any
problem triggers one repair round; a second failure fails the stage (-> escalate).
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from agent.tools.vocab import Action, Category, Component

EVIDENCE_ID = re.compile(r"^E\d+$")


class Cited(BaseModel):
    statement: str = Field(max_length=400)
    evidence_ids: list[str] = Field(description="Evidence ids (E1, E2, ...) that show it.")


class TriageOut(BaseModel):
    summary: str = Field(max_length=800, description="What is happening, in 2-4 sentences.")
    affected_services: list[Component] = Field(min_length=1, max_length=8)
    severity: Literal["critical", "warning"]
    symptoms: list[Cited] = Field(max_length=8)
    suspected_categories: list[Category] = Field(min_length=1, max_length=4)
    first_questions: list[str] = Field(max_length=6, description="What to check next.")


class TimelineEntry(BaseModel):
    time: str = Field(max_length=40, description="UTC, e.g. 17:58:23Z")
    event: str = Field(max_length=300)
    evidence_ids: list[str]


class InvestigateOut(BaseModel):
    findings: list[Cited] = Field(min_length=1, max_length=12)
    timeline: list[TimelineEntry] = Field(max_length=12)
    ruled_out: list[Cited] = Field(max_length=8)
    open_questions: list[str] = Field(max_length=5)


class Hypothesis(BaseModel):
    service: Component
    category: Category
    mechanism: str = Field(max_length=600, description="How the cause produces the symptoms.")
    trigger: str = Field(max_length=300, description='The change or event, or "unknown".')
    confidence: float = Field(ge=0, le=1)
    supporting_evidence: list[str] = Field(min_length=1)
    contradicting_evidence: list[str]
    discriminating_check: str = Field(max_length=300)


class RootCauseOut(BaseModel):
    hypotheses: list[Hypothesis] = Field(min_length=1, max_length=3)


class Check(BaseModel):
    question: str = Field(max_length=300)
    result: str = Field(max_length=500)
    evidence_ids: list[str]


class ConfirmOut(BaseModel):
    checks: list[Check] = Field(min_length=1, max_length=6)


class PlannedAction(BaseModel):
    action: Action
    service: Component | None = None
    tag: str | None = Field(default=None, description="rollback: the release to go back to")
    replicas: int | None = None
    key: str | None = None
    value: str | None = Field(default=None, description="set_config value, as text")
    flag: str | None = None
    enabled: bool | None = None
    pid: int | None = None
    expected_application_name: str | None = None
    expected_backend_start: str | None = None
    filter_application_name: str | None = None
    filter_state: str | None = None
    filter_min_age_seconds: int | None = None
    filter_max_count: int | None = None
    why: str = Field(max_length=300)


class PlanOut(BaseModel):
    outcome: Literal["resolve", "mitigate_and_escalate", "escalate_only"]
    actions: list[PlannedAction] = Field(max_length=4)
    rationale: str = Field(max_length=800)
    expected_effect: str = Field(max_length=400)
    risks: str = Field(max_length=400)
    evidence_ids: list[str] = Field(min_length=1)


class SingleOut(BaseModel):
    summary: str = Field(max_length=800)
    affected_services: list[Component] = Field(min_length=1, max_length=8)
    severity: Literal["critical", "warning"]
    findings: list[Cited] = Field(min_length=1, max_length=12)
    hypotheses: list[Hypothesis] = Field(min_length=1, max_length=3)
    plan: PlanOut


class PostmortemOut(BaseModel):
    title: str = Field(max_length=120)
    summary: str = Field(max_length=1500)
    impact: str = Field(max_length=1000)
    root_cause: str = Field(max_length=1500)
    went_well: list[str] = Field(max_length=6)
    went_wrong: list[str] = Field(max_length=6)
    action_items: list[str] = Field(max_length=8, description="Each with an owning team.")


OUTPUTS: dict[str, type[BaseModel]] = {
    "triage": TriageOut,
    "investigate": InvestigateOut,
    "root_cause": RootCauseOut,
    "confirm": ConfirmOut,
    "plan": PlanOut,
    "single": SingleOut,
    "postmortem": PostmortemOut,
}


# ------------------------------------------------------------------------- checks in code ---


def cited(value: Any) -> list[str]:
    """Every evidence id cited anywhere in an output (fields named evidence_ids/*_evidence)."""
    found: list[str] = []
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("evidence_ids", "supporting_evidence", "contradicting_evidence"):
                found += [str(x) for x in item or []]
            else:
                found += cited(item)
    elif isinstance(value, list):
        for item in value:
            found += cited(item)
    return found


def unknown_evidence(output: BaseModel, known: set[str]) -> list[str]:
    return sorted({e for e in cited(output) if e not in known}, key=_eid_order)


def _eid_order(eid: str) -> tuple[int, str]:
    return (int(eid[1:]), eid) if EVIDENCE_ID.match(eid) else (10**9, eid)


class ActionError(ValueError):
    pass


def _need(a: PlannedAction, *names: str) -> None:
    missing = [n for n in names if getattr(a, n) is None]
    if missing:
        raise ActionError(f"{a.action} needs {', '.join(missing)}")


def to_params(a: PlannedAction, policy: dict[str, Any]) -> dict[str, Any]:
    """The executor request body (without incident_id) for one planned action."""
    if a.action == "restart":
        _need(a, "service")
        return {"service": a.service}
    if a.action == "rollback":
        _need(a, "service", "tag")
        return {"service": a.service, "tag": a.tag}
    if a.action == "scale":
        _need(a, "service", "replicas")
        return {"service": a.service, "replicas": a.replicas}
    if a.action == "set_config":
        _need(a, "service", "key", "value")
        spec = (policy.get("config_keys") or {}).get(a.key) or {}
        value: Any = a.value
        try:
            if spec.get("type") == "int":
                value = int(str(a.value))
            elif spec.get("type") == "number":
                value = float(str(a.value))
        except ValueError as exc:
            raise ActionError(f"set_config {a.key} needs a {spec.get('type')} value") from exc
        return {"service": a.service, "key": a.key, "value": value}
    if a.action == "toggle_flag":
        _need(a, "flag", "enabled")
        return {"flag": a.flag, "enabled": a.enabled}
    if a.action == "pg_terminate":
        pid_mode = a.pid is not None
        filter_mode = a.filter_application_name is not None
        if pid_mode == filter_mode:
            raise ActionError("pg_terminate needs either pid fields or filter fields")
        if pid_mode:
            _need(a, "pid", "expected_application_name", "expected_backend_start")
            return {
                "pid": a.pid,
                "expected_application_name": a.expected_application_name,
                "expected_backend_start": a.expected_backend_start,
            }
        _need(a, "filter_state", "filter_min_age_seconds", "filter_max_count")
        return {
            "filter": {
                "application_name": a.filter_application_name,
                "state": a.filter_state,
                "min_age_seconds": a.filter_min_age_seconds,
                "max_count": a.filter_max_count,
            }
        }
    raise ActionError(f"unknown action {a.action}")


def plan_actions(plan: PlanOut, policy: dict[str, Any]) -> list[dict[str, Any]]:
    """[{action, params, why}] in executor format; raises ActionError on the first bad one."""
    return [
        {"action": a.action, "params": to_params(a, policy), "why": a.why} for a in plan.actions
    ]


def plan_problems(plan: PlanOut, policy: dict[str, Any], max_actions: int) -> list[str]:
    problems = []
    if plan.outcome != "escalate_only" and not plan.actions:
        problems.append(f"outcome {plan.outcome} needs at least one action")
    if len(plan.actions) > max_actions:
        problems.append(f"at most {max_actions} actions")
    for i, a in enumerate(plan.actions, 1):
        try:
            to_params(a, policy)
        except ActionError as exc:
            problems.append(f"action {i}: {exc}")
    return problems


def problems(
    stage: str, output: BaseModel, known: set[str], policy: dict, max_actions: int
) -> list[str]:
    """Everything code refuses in a stage's answer (empty = accepted)."""
    out: list[str] = []
    unknown = unknown_evidence(output, known)
    if unknown:
        out.append(
            "these evidence ids do not exist: "
            + ", ".join(unknown)
            + "; cite only ids from tool results or the case file"
        )
    plan = output.plan if isinstance(output, SingleOut) else output
    if isinstance(plan, PlanOut):
        out += plan_problems(plan, policy, max_actions)
    return out
