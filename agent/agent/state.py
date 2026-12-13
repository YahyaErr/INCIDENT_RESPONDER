"""The graph's state: one per incident (LangGraph thread_id = incident_id), checkpointed in ops-db.

Nodes return partial updates. `evidence` merges (each tool result adds an entry); everything else
is replaced by the value a node returns. Counters are absolute values, set by code, never by the
model.
"""

from __future__ import annotations

from typing import Annotated, Any, TypedDict


def merge_evidence(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    """Evidence ids are assigned once (E1, E2, ...); later entries never overwrite earlier ones."""
    out = dict(left or {})
    for key, value in (right or {}).items():
        out.setdefault(key, value)
    return out


class State(TypedDict, total=False):
    incident_id: str
    mode: str  # staged | single
    alerts: list[dict[str, Any]]  # alerts known when the graph started (more arrive as events)

    triage: dict[str, Any] | None
    # evidence_id -> {tool, args, query, summary} (agent/tools: ids assigned in code)
    evidence: Annotated[dict[str, Any], merge_evidence]
    findings: list[dict[str, Any]]
    investigation: dict[str, Any] | None  # findings, timeline, ruled out, open questions
    hypotheses: list[dict[str, Any]]  # ranked, highest confidence first
    confirm_rounds: int
    confirmations: list[dict[str, Any]]  # discriminating checks from confirm rounds

    plan: dict[str, Any] | None  # outcome, actions (executor request format), expected_effect...
    guard_retries: int
    guard_reason: str | None  # why the guard refused the last plan (None = passed)

    proposal_id: str | None
    decision: dict[str, Any] | None  # {"decision": approve|reject|timeout, "by", "reason"}
    tokens: list[str]  # one approval token per action; cleared after execute

    execution: list[dict[str, Any]]  # action results of the last execute
    verification: dict[str, Any] | None
    fix_attempts: int

    outcome: str | None  # final: resolved | mitigated_and_escalated | escalated
    escalation_reason: str | None
    escalated_to: str | None  # team from catalog/escalation.yaml
    stage_error: str | None  # a stage failed or hit a limit; routes to escalate

    steps: int  # model + tool steps across all stages
    llm_tokens: int  # total tokens used
