"""postmortem: a blameless report for every closed incident, resolved or escalated.

Code builds everything factual: the timeline (from the incident's events, with their sequence
numbers), the facts table (start, recovery, outcome, escalation), the actions, the verification
and the agent's own usage (model calls, tokens, prompt versions, tool calls). The model writes
only the narrative (PostmortemOut). Every citation in it, [E3] (evidence) or [#12] (event seq),
is checked in code against what exists; summary, impact and root_cause must cite at least one.
One repair, then the report goes out without a narrative (it never blocks closing).
The markdown is stored in the postmortem_written event; `make postmortem id=` writes it to
reports/<incident>.md.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel

from agent import prompts
from agent.llm import Caller, LLMFailed
from agent.schemas import PostmortemOut
from agent.stages import Deps, case_file
from agent.state import State

CITATION = re.compile(r"\[([^\[\]]{1,80})\]")
REF = re.compile(r"^(E\d+|#\d+)$")
MUST_CITE = ("summary", "impact", "root_cause")
TIMELINE_LIMIT = 60


# ---------------------------------------------------------------------------- citations ---


def citations(text: str) -> list[str]:
    """Every [E3] / [#12] reference, also inside [E3, #12]."""
    found = []
    for group in CITATION.findall(text):
        for part in re.split(r"[,;\s]+", group.strip()):
            if REF.match(part):
                found.append(part)
    return found


def narrative_problems(out: PostmortemOut, evidence: set[str], seqs: set[int]) -> list[str]:
    problems: list[str] = []
    fields: dict[str, list[str]] = {
        "summary": [out.summary],
        "impact": [out.impact],
        "root_cause": [out.root_cause],
        "went_well": out.went_well,
        "went_wrong": out.went_wrong,
        "action_items": out.action_items,
    }
    unknown: set[str] = set()
    for name, texts in fields.items():
        refs = [r for t in texts for r in citations(t)]
        if name in MUST_CITE and not refs:
            problems.append(f"{name} cites nothing: cite evidence [E#] or events [#seq]")
        for r in refs:
            if (r.startswith("E") and r not in evidence) or (
                r.startswith("#") and int(r[1:]) not in seqs
            ):
                unknown.add(r)
    if unknown:
        problems.append(
            f"these citations do not exist: {', '.join(sorted(unknown))}; "
            "use only evidence ids and event sequence numbers from the case file"
        )
    return problems


# ----------------------------------------------------------------------------- timeline ---


def _hms(ts: Any) -> str:
    return ts.strftime("%H:%M:%S") if isinstance(ts, datetime) else str(ts)[11:19]


def _offset(ts: Any, t0: datetime | None) -> str:
    if not (isinstance(ts, datetime) and t0):
        return ""
    s = int((ts - t0).total_seconds())
    sign = "-" if s < 0 else "+"
    s = abs(s)
    return f"{sign}{s // 60}:{s % 60:02d}"


def _actions(actions: list[dict[str, Any]]) -> str:
    return ", ".join(
        f"{a.get('action')} "
        + " ".join(f"{k}={v}" for k, v in sorted((a.get("params") or {}).items()))
        for a in actions
    )


def describe(event: dict[str, Any]) -> str | None:
    """One timeline line per event that a reader cares about (None = not in the timeline)."""
    p = event.get("payload") or {}
    kind = event["type"]
    if kind == "alert_received":
        extra = " (attached)" if p.get("correlated") else ""
        name, service, severity = p.get("alertname"), p.get("service"), p.get("severity")
        return f"alert {name} firing on {service} ({severity}){extra}"
    if kind == "alert_resolved":
        return f"alert {p.get('alertname')} on {p.get('service')} resolved"
    if kind == "incident_queued":
        return f"queued behind {p.get('behind')}"
    if kind == "incident_started":
        return f"agent started ({p.get('mode')})"
    if kind == "resumed":
        return "agent resumed after a restart"
    if kind == "stage_output":
        stage, update = p.get("stage"), p.get("update") or {}
        if update.get("stage_error"):
            return f"{stage} failed: {update['stage_error']}"
        if stage == "triage" and update.get("triage"):
            t = update["triage"]
            return f"triage: {t.get('severity')}, {t.get('summary')}"
        if stage in ("root_cause", "confirm", "single") and update.get("hypotheses"):
            h = update["hypotheses"][0]
            return (
                f"{stage}: top hypothesis {h.get('service')} / {h.get('category')} "
                f"({float(h.get('confidence') or 0):.2f}): {h.get('mechanism')}"
            )
        if stage == "plan" and update.get("plan"):
            plan = update["plan"]
            return f"plan: {plan.get('outcome')}: {_actions(plan.get('actions') or []) or '-'}"
        return None
    if kind == "guard_decision":
        if p.get("passed"):
            return "guard passed the plan (policy + executor dry run)"
        return f"guard refused the plan: {'; '.join(p.get('problems') or [])}"
    if kind == "proposal_created":
        return f"proposal {p.get('proposal_id')}: {_actions(p.get('actions') or [])}"
    if kind == "approval_decision":
        why = f": {p['reason']}" if p.get("reason") else ""
        return f"{p.get('proposal_id')} {p.get('decision')} by {p.get('by')}{why}"
    if kind == "action_result":
        state = "done" if p.get("ok") else f"FAILED (HTTP {p.get('status')}: {p.get('reason')})"
        return f"executed {_actions([p])}: {state}"
    if kind == "verification_result":
        if p.get("recovered"):
            return f"verified: recovered, SLOs met since {str(p.get('resolved_at'))[11:19]}"
        return f"verification: not recovered after {p.get('seconds')} s: " + "; ".join(
            p.get("failing") or []
        )
    if kind == "escalated":
        return f"escalated to {p.get('team')}: {p.get('reason')}"
    if kind == "error":
        return f"agent error: {p.get('error')}"
    return None


def timeline(events: list[dict[str, Any]], t0: datetime | None) -> list[dict[str, Any]]:
    rows = []
    for e in events:
        text = describe(e)
        if text:
            text = " ".join(text.split())
            rows.append(
                {
                    "seq": e["seq"],
                    "time": _hms(e["ts"]),
                    "offset": _offset(e["ts"], t0),
                    "text": text[:300],
                }
            )
    if len(rows) > TIMELINE_LIMIT:  # keep the start and the end
        half = TIMELINE_LIMIT // 2
        rows = rows[:half] + [{"seq": "", "time": "", "offset": "", "text": "..."}] + rows[-half:]
    return rows


def usage(events: list[dict[str, Any]]) -> dict[str, Any]:
    calls = [e["payload"] for e in events if e["type"] == "llm_call"]
    per_stage: dict[str, dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "errors": 0, "tokens": 0, "ms": 0}
    )
    prompts_used: set[str] = set()
    models: set[str] = set()
    for c in calls:
        s = per_stage[c.get("stage", "?")]
        s["calls"] += 1
        s["errors"] += 1 if c.get("error") else 0
        s["tokens"] += int(c.get("total_tokens") or 0)
        s["ms"] += int(c.get("latency_ms") or 0)
        prompts_used.add(f"{c.get('prompt')}@v{c.get('prompt_version')}")
        models.add(str(c.get("model")))
    tools = Counter(e["payload"].get("tool") for e in events if e["type"] == "tool_call")
    return {
        "per_stage": dict(per_stage),
        "models": sorted(models),
        "prompts": sorted(prompts_used),
        "tool_calls": sum(tools.values()),
        "tools": dict(tools.most_common()),
    }


# ------------------------------------------------------------------------------ markdown ---


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    s = int(seconds)
    return f"{s // 60} min {s % 60:02d} s"


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render(
    state: State,
    incident: dict[str, Any],
    events: list[dict[str, Any]],
    outcome: str,
    narrative: dict[str, Any] | None,
    narrative_error: str | None,
) -> str:
    iid = state["incident_id"]
    t0: datetime | None = incident.get("t0")
    verification = state.get("verification") or {}
    resolved_at = verification.get("resolved_at") if verification.get("recovered") else None
    recovered_s = None
    if resolved_at and t0:
        recovered_s = (datetime.fromisoformat(str(resolved_at)) - t0).total_seconds()
    proposals = [e for e in events if e["type"] == "proposal_created"]
    decisions = [e for e in events if e["type"] == "approval_decision"]
    first_proposal_s = (proposals[0]["ts"] - t0).total_seconds() if proposals and t0 else None
    waits = [
        (d["ts"] - p["ts"]).total_seconds()
        for p, d in zip(proposals, decisions, strict=False)
        if isinstance(d["ts"], datetime)
    ]
    escalated = next((e["payload"] for e in reversed(events) if e["type"] == "escalated"), None)
    title = (narrative or {}).get("title") or f"{iid}: {outcome}"
    lines = [f"# Postmortem: {title}", ""]
    lines += [
        "| | |",
        "|---|---|",
        f"| Incident | {iid} ({incident.get('mode')} agent) |",
        f"| Outcome | {outcome} |",
        f"| Started (first alert) | {t0.isoformat() if t0 else '-'} |",
        f"| SLOs met again | {resolved_at or '-'} |",
        f"| Time to recover | {_duration(recovered_s)} |",
        f"| Time to first proposal | {_duration(first_proposal_s)} |",
        f"| Waiting for approval | {_duration(sum(waits)) if waits else '-'} |",
        f"| Fix attempts | {state.get('fix_attempts', 0)} |",
    ]
    if escalated:
        lines.append(f"| Escalated to | {escalated.get('team')} ({escalated.get('because')}) |")
        lines.append(f"| Escalation reason | {_cell(escalated.get('reason'))} |")
    lines.append("")
    if narrative:
        lines += ["## Summary", "", narrative["summary"], "", "## Impact", "", narrative["impact"]]
        lines += ["", "## Root cause", "", narrative["root_cause"], ""]
    else:
        lines += ["## Summary", "", f"(no narrative: {narrative_error})", ""]
    hypotheses = state.get("hypotheses") or []
    if hypotheses:
        lines += ["## Hypotheses (final ranking)", ""]
        for h in hypotheses:
            refs = ", ".join(h.get("supporting_evidence") or [])
            lines.append(
                f"- [{float(h.get('confidence') or 0):.2f}] {h.get('service')} / "
                f"{h.get('category')}: {h.get('mechanism')} (trigger: {h.get('trigger')}; {refs})"
            )
        lines.append("")
    lines += [
        "## Timeline",
        "",
        "| time (UTC) | from start | # | what happened |",
        "|---|---|---|---|",
    ]
    for row in timeline(events, t0):
        lines.append(f"| {row['time']} | {row['offset']} | {row['seq']} | {_cell(row['text'])} |")
    lines.append("")
    results = [e["payload"] for e in events if e["type"] == "action_result"]
    lines += ["## Actions taken", ""]
    lines += [
        f"- {_actions([r])}: {'done' if r.get('ok') else 'failed'}"
        f" (executor audit {r.get('audit_id') or '-'}; {r.get('reason') or ''})"
        for r in results
    ] or ["- none"]
    lines.append("")
    if narrative:
        for heading, key in (
            ("What went well", "went_well"),
            ("What went wrong", "went_wrong"),
            ("Action items", "action_items"),
        ):
            lines += [f"## {heading}", ""] + [f"- {x}" for x in narrative[key] or ["-"]] + [""]
    evidence = state.get("evidence") or {}
    refs = []
    if narrative:
        text = " ".join(
            [narrative["summary"], narrative["impact"], narrative["root_cause"]]
            + narrative["went_well"]
            + narrative["went_wrong"]
            + narrative["action_items"]
        )
        refs = [r for r in dict.fromkeys(citations(text)) if r.startswith("E")]
    if refs:
        lines += ["## Evidence cited", ""]
        for eid in refs:
            item = evidence.get(eid) or {}
            first = (str(item.get("summary") or "").splitlines() or [""])[0]
            lines.append(f"- **{eid}** {item.get('tool')}: `{_cell(item.get('query'))}`")
            lines.append(f"  {_cell(first)[:200]}")
        lines.append("")
    use = usage(events)
    lines += ["## Agent run", ""]
    models, used_prompts = ", ".join(use["models"]) or "-", ", ".join(use["prompts"])
    tools = ", ".join(f"{k} {v}" for k, v in use["tools"].items())
    lines.append(f"- models: {models}; prompts: {used_prompts}")
    lines.append(f"- tool calls: {use['tool_calls']} ({tools})")
    for stage, s in use["per_stage"].items():
        lines.append(
            f"- {stage}: {s['calls']} model calls ({s['errors']} failed), {s['tokens']} tokens, "
            f"{s['ms'] / 1000:.0f} s"
        )
    lines += [
        "",
        "Citations: [E#] = evidence (a recorded tool result), [#n] = event n of this incident "
        "(`make incident id=`).",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------------- node ---


def outcome_of(state: State) -> str:
    verification = state.get("verification") or {}
    return state.get("outcome") or (
        "resolved"
        if verification.get("recovered") and (state.get("plan") or {}).get("outcome") == "resolve"
        else "escalated"
    )


def facts_text(rows: list[dict[str, Any]], state: State, outcome: str) -> str:
    lines = [f"Outcome: {outcome}."]
    if state.get("escalation_reason"):
        lines.append(f"Escalated to {state.get('escalated_to')}: {state['escalation_reason']}.")
    lines.append("Timeline (event sequence number, time, what happened):")
    lines += [f"[#{r['seq']}] {r['time']} ({r['offset']}): {r['text']}" for r in rows if r["seq"]]
    return "\n".join(lines)


async def write_narrative(
    deps: Deps, state: State, events: list[dict[str, Any]], outcome: str, t0: datetime | None
) -> tuple[dict[str, Any] | None, str | None, int]:
    iid = state["incident_id"]
    cfg = deps.config
    if (state.get("llm_tokens") or 0) >= cfg.max_incident_tokens:
        return None, "the incident's token budget is used up", 0
    system, prompt = prompts.load("system"), prompts.load("postmortem")
    model_name = cfg.model("postmortem")

    async def record(type_: str, payload: dict[str, Any]) -> int:
        return await deps.record(iid, type_, payload)

    caller = Caller(
        deps.model_factory("postmortem", model_name),
        model_name,
        "postmortem",
        prompt,
        record,
        cfg,
        sleep=deps.sleep,
    )
    rows = timeline(events, t0)
    case = case_file(state, "postmortem", deps.clock(), t0.timestamp() if t0 else None)
    messages: list[BaseMessage] = [
        SystemMessage(f"{system.text}\n\n{prompt.text}"),
        HumanMessage(f"{case}\n\n{facts_text(rows, state, outcome)}\n\nWrite the narrative."),
    ]
    known_e = set(state.get("evidence") or {})
    known_seq = {int(e["seq"]) for e in events}
    limits = cfg.limits["postmortem"]

    async def attempt() -> tuple[dict[str, Any] | None, str | None]:
        for repair in range(2):
            try:
                result = await caller.answer(messages, PostmortemOut)
            except LLMFailed as exc:
                return None, str(exc)
            parsed: BaseModel | None = result.get("parsed")
            if parsed is None:
                found = [f"not valid JSON for the schema: {result.get('parsing_error')}"[:500]]
            else:
                found = narrative_problems(parsed, known_e, known_seq)  # type: ignore[arg-type]
            if not found:
                return parsed.model_dump(mode="json"), None  # type: ignore[union-attr]
            await record(
                "validation_error",
                {"stage": "postmortem", "attempt": repair + 1, "problems": found},
            )
            if caller.usage.total >= limits.tokens:
                return None, f"postmortem: token limit ({limits.tokens}) reached"
            raw = result.get("raw")
            if isinstance(raw, AIMessage) and raw.content:
                content = raw.content if isinstance(raw.content, str) else str(raw.content)
                messages.append(AIMessage(content=content))
            messages.append(
                HumanMessage(
                    "Your answer was refused:\n- " + "\n- ".join(found) + "\nAnswer again."
                )
            )
        return None, f"postmortem: invalid narrative after one repair: {'; '.join(found)}"[:500]

    try:
        narrative, error = await asyncio.wait_for(attempt(), timeout=limits.seconds)
    except TimeoutError:
        narrative, error = None, f"postmortem: time limit ({limits.seconds} s) reached"
    return narrative, error, caller.usage.total


def postmortem_node(deps: Deps):
    async def postmortem(state: State) -> dict[str, Any]:
        iid = state["incident_id"]
        outcome = outcome_of(state)
        incident = await deps.store.incident(iid) or {}
        t0 = incident.get("t0")
        events = await deps.store.events(iid)
        narrative, error, used = await write_narrative(deps, state, events, outcome, t0)
        events = await deps.store.events(iid)  # the llm_call events are part of the record
        markdown = render(state, incident, events, outcome, narrative, error)
        await deps.record(
            iid,
            "postmortem_written",
            {
                "outcome": outcome,
                "title": (narrative or {}).get("title"),
                "narrative": narrative,
                "narrative_error": error,
                "markdown": markdown,
            },
        )
        return {"outcome": outcome, "llm_tokens": (state.get("llm_tokens") or 0) + used}

    postmortem.__name__ = "postmortem"
    return postmortem
