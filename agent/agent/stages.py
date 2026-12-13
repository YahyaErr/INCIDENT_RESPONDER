"""LLM stages (triage, investigate, root_cause, confirm, plan, single) as small subgraphs.

Each stage is its own StateGraph:

    START -> model -> tools -> model -> ... -> answer [-> answer (one repair)] -> END

`model` asks the stage's model for the next step with the stage's tools bound; `tools` runs the
calls it asked for (in parallel, results with evidence ids); `answer` asks for the structured
answer without tools and checks it in code. The edges are code: tool calls go to `tools`, no tool
calls go to `answer`, a limit (steps, seconds, tokens) or a failed model call ends the stage
with an error, which the outer graph routes to escalate. The model never names the next node.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, TypedDict

import httpx
import yaml
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

from agent import metrics, prompts
from agent.config import Config
from agent.llm import Caller, LLMFailed
from agent.schemas import OUTPUTS, PlanOut, SingleOut, plan_actions, problems
from agent.state import State
from agent.store import Store
from agent.tools import ToolContext, tools_for
from agent.tools.base import clock_text

LLM_STAGES = ("triage", "investigate", "root_cause", "confirm", "plan", "single")
EVIDENCE_BUDGET = 40_000  # characters of full evidence summaries in a case file
ANSWER = (
    "Give your final answer for this stage now, as JSON matching the required schema. Do not "
    "call tools. Cite only evidence ids that exist."
)
LAST_STEP = (
    "This is your last step in this stage: do not call more tools; say you are ready to answer."
)


@dataclass
class Deps:
    """What the stage, guard, execute and verify nodes need from the outside world."""

    store: Store
    config: Config
    catalog_dir: Path
    gateway: httpx.AsyncClient
    executor: httpx.AsyncClient
    model_factory: Callable[[str, str], BaseChatModel]
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep

    async def record(self, incident_id: str, type_: str, payload: dict[str, Any]) -> int:
        return await self.store.append(incident_id, type_, payload)

    async def tool_context(self, state: State) -> ToolContext:
        incident = await self.store.incident(state["incident_id"])
        t0 = incident.get("t0") if incident else None
        return ToolContext(
            state["incident_id"],
            self.gateway,
            self.executor,
            self.catalog_dir,
            responder_id=self.config.responder_id,
            t0=t0.timestamp() if t0 else None,
            clock=self.clock,
        ).seed(state.get("evidence"))


@cache
def _policy(path: Path, mtime: float) -> dict[str, Any]:
    return yaml.safe_load(path.read_text()) or {}


def load_policy(catalog_dir: Path) -> dict[str, Any]:
    path = catalog_dir / "policy.yaml"
    return _policy(path, path.stat().st_mtime)


# ------------------------------------------------------------------------------ case file ---


def _json(value: Any) -> str:
    return json.dumps(value, separators=(", ", ": "), default=str, ensure_ascii=False)


def evidence_text(evidence: dict[str, Any], budget: int = EVIDENCE_BUDGET) -> list[str]:
    """Full summaries, newest first, until the budget; older ones as one-line index entries."""
    ids = sorted(evidence, key=lambda e: int(e[1:]) if e[1:].isdigit() else 0, reverse=True)
    full, short, used = [], [], 0
    for eid in ids:
        item = evidence[eid] or {}
        head = f"[{eid}] {item.get('tool')} {_json(item.get('args') or {})}"
        body = f"{head}\nquery: {item.get('query')}\n{item.get('summary')}"
        if used + len(body) <= budget:
            full.append(body)
            used += len(body)
        else:
            short.append(f"{head}: {str(item.get('summary') or '').splitlines()[0][:150]}")
    return list(reversed(full)) + (
        ["(older evidence, summary first lines:)"] + short if short else []
    )


def case_file(state: State, stage: str, now: float, t0: float | None) -> str:
    parts = [
        f"Incident {state['incident_id']}. Now {clock_text(now)}."
        + (f" Incident start (first alert) {clock_text(t0)}." if t0 else ""),
        "Alerts received:\n"
        + "\n".join(
            f"- {a.get('status')} {a.get('alertname')} service={a.get('service')} "
            f"severity={a.get('severity')} since {a.get('starts_at')}: {a.get('summary') or ''}"
            for a in state.get("alerts") or []
        ),
    ]
    if state.get("triage") and stage != "triage":
        parts.append("Triage:\n" + _json(state["triage"]))
    if state.get("investigation") and stage not in ("triage", "investigate"):
        parts.append("Investigation:\n" + _json(state["investigation"]))
    if state.get("confirmations") and stage in ("root_cause", "plan", "postmortem"):
        parts.append("Discriminating checks done:\n" + _json(state["confirmations"]))
    if state.get("hypotheses") and stage in ("confirm", "plan", "root_cause", "postmortem"):
        parts.append("Current hypotheses (ranked):\n" + _json(state["hypotheses"]))
    history = []
    if state.get("plan") and stage in ("plan", "root_cause", "single", "postmortem"):
        history.append("Previous plan: " + _json(state["plan"]))
    if state.get("guard_reason") and stage in ("plan", "single"):
        history.append("The guard refused the previous plan: " + str(state["guard_reason"]))
    if state.get("decision") and stage in ("plan", "root_cause", "single", "postmortem"):
        history.append("Human decision on the previous proposal: " + _json(state["decision"]))
    if state.get("execution") and stage in ("plan", "root_cause", "single", "postmortem"):
        history.append("Executed: " + _json(state["execution"]))
    if state.get("verification") and stage in ("plan", "root_cause", "single", "postmortem"):
        history.append("Verification after the fix: " + _json(state["verification"]))
    if history:
        parts.append("History:\n" + "\n".join(history))
    if state.get("evidence") and stage != "triage":
        parts.append("Evidence so far:\n" + "\n\n".join(evidence_text(state["evidence"])))
    return "\n\n".join(parts)


# ---------------------------------------------------------------------- stage subgraph ---


class StageState(TypedDict, total=False):
    messages: list[BaseMessage]
    steps: int
    error: str | None
    output: dict[str, Any] | None
    repair: str | None
    repairs: int


@dataclass
class StageRun:
    """One run of one stage for one incident."""

    stage: str
    deps: Deps
    state: State
    ctx: ToolContext
    caller: Caller
    tools: list
    started: float = field(default_factory=time.monotonic)

    @property
    def limits(self):
        return self.deps.config.limits[self.stage]

    async def record(self, type_: str, payload: dict[str, Any]) -> int:
        return await self.deps.record(self.state["incident_id"], type_, payload)

    def over_limit(self) -> str | None:
        lim, cfg = self.limits, self.deps.config
        if time.monotonic() - self.started > lim.seconds:
            return f"{self.stage}: time limit ({lim.seconds:.0f}s) reached"
        if self.caller.usage.total > lim.tokens:
            return f"{self.stage}: token limit ({lim.tokens}) reached"
        if (self.state.get("llm_tokens") or 0) + self.caller.usage.total > cfg.max_incident_tokens:
            return f"{self.stage}: incident token limit ({cfg.max_incident_tokens}) reached"
        return None

    # -- nodes --

    async def model(self, s: StageState) -> StageState:
        if reason := self.over_limit():
            return {"error": reason}
        messages = list(s["messages"])
        steps = s.get("steps", 0) + 1
        if steps == self.limits.steps:
            messages.append(HumanMessage(LAST_STEP))
        try:
            reply = await self.caller.step(messages, self.tools)
        except LLMFailed as exc:
            return {"error": str(exc), "steps": steps}
        return {"messages": [*messages, reply], "steps": steps}

    async def run_tools(self, s: StageState) -> StageState:
        reply = s["messages"][-1]
        calls = list(getattr(reply, "tool_calls", []) or [])
        cap = self.deps.config.max_tool_calls_per_step
        by_name = {t.name: t for t in self.tools}

        async def one(call: dict[str, Any], index: int) -> ToolMessage:
            name, cid = call.get("name"), call.get("id") or f"call-{index}"
            await self.record(
                "tool_call",
                {"stage": self.stage, "tool": name, "args": call.get("args"), "call_id": cid},
            )
            if index >= cap:
                message = ToolMessage(
                    f"error: more than {cap} tool calls in one step; this one was not run",
                    tool_call_id=cid,
                    name=name,
                    status="error",
                )
            elif name not in by_name:
                message = ToolMessage(
                    f"error: no tool named {name} in this stage; available: {', '.join(by_name)}",
                    tool_call_id=cid,
                    name=name,
                    status="error",
                )
            else:
                message = await by_name[name].ainvoke({**call, "id": cid, "type": "tool_call"})
            artifact = getattr(message, "artifact", None) or {}
            ok = bool(artifact.get("ok"))
            metrics.TOOL_CALLS.labels(metrics.label(), str(name), "ok" if ok else "error").inc()
            await self.record(
                "tool_result",
                {
                    "stage": self.stage,
                    "tool": name,
                    "call_id": cid,
                    "ok": ok,
                    "evidence_id": artifact.get("evidence_id"),
                    "query": artifact.get("query"),
                    "summary": artifact.get("summary") or str(message.content)[:1500],
                },
            )
            return message

        results = await asyncio.gather(*(one(c, i) for i, c in enumerate(calls)))
        update: StageState = {"messages": [*s["messages"], *results]}
        if reason := self.over_limit():
            update["error"] = reason
        return update

    async def answer(self, s: StageState) -> StageState:
        if reason := self.over_limit():
            return {"error": reason}
        schema = OUTPUTS[self.stage]
        messages = [m for m in s["messages"]]
        # A conversation must not end on a model turn that asked for tools it did not get.
        if isinstance(messages[-1], AIMessage) and messages[-1].tool_calls:
            messages = messages[:-1]
        messages.append(HumanMessage(s.get("repair") or ANSWER))
        try:
            result = await self.caller.answer(messages, schema)
        except LLMFailed as exc:
            return {"error": str(exc)}
        parsed = result.get("parsed")
        raw = result.get("raw")
        if parsed is None:
            found = [
                f"the answer is not valid JSON for the schema: {result.get('parsing_error')}"[:600]
            ]
        else:
            found = self.check(parsed)
        if not found:
            return {"output": parsed.model_dump(mode="json"), "repair": None}
        await self.record(
            "validation_error",
            {"stage": self.stage, "attempt": s.get("repairs", 0) + 1, "problems": found},
        )
        if s.get("repairs", 0) >= 1:
            return {
                "error": f"{self.stage}: invalid answer after one repair: {'; '.join(found)}"[:800]
            }
        previous = raw.content if isinstance(raw, AIMessage) else str(raw)
        repair = (
            "Your answer was refused:\n- "
            + "\n- ".join(found)
            + "\nAnswer again with corrected JSON. Do not call tools."
        )
        history = [*messages[:-1], HumanMessage(s.get("repair") or ANSWER)]
        if previous:
            history.append(
                AIMessage(content=previous if isinstance(previous, str) else _json(previous))
            )
        return {"messages": history, "repair": repair, "repairs": s.get("repairs", 0) + 1}

    def check(self, parsed: BaseModel) -> list[str]:
        known = set(self.state.get("evidence") or {}) | set(self.ctx.evidence)
        policy = load_policy(self.deps.catalog_dir)
        return problems(self.stage, parsed, known, policy, self.deps.config.max_actions)

    # -- routing (code) --

    def after_model(self, s: StageState) -> str:
        if s.get("error"):
            return END
        last = s["messages"][-1]
        if isinstance(last, AIMessage) and last.tool_calls:
            # told on its last step not to call tools, it still did: the limit is reached
            if s.get("steps", 0) >= self.limits.steps:
                return "limit"
            return "tools"
        return "answer"

    def after_tools(self, s: StageState) -> str:
        return END if s.get("error") else "model"

    def after_answer(self, s: StageState) -> str:
        if s.get("error") or s.get("output") is not None:
            return END
        return "answer"

    async def limit(self, s: StageState) -> StageState:
        return {"error": f"{self.stage}: step limit ({self.limits.steps}) reached"}

    def graph(self):
        g = StateGraph(StageState)
        g.add_node("model", self.model)
        g.add_node("tools", self.run_tools)
        g.add_node("answer", self.answer)
        g.add_node("limit", self.limit)
        first = "model" if self.limits.steps > 0 and self.tools else "answer"
        g.add_conditional_edges(START, lambda s: first, ["model", "answer"])
        g.add_conditional_edges("model", self.after_model, ["tools", "answer", "limit", END])
        g.add_conditional_edges("tools", self.after_tools, ["model", END])
        g.add_conditional_edges("answer", self.after_answer, ["answer", END])
        g.add_conditional_edges("limit", lambda s: END, [END])
        return g.compile()


# -------------------------------------------------------------------- outer graph nodes ---


def _sorted_hypotheses(hypotheses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(hypotheses, key=lambda h: -float(h.get("confidence", 0)))


def _plan_state(plan: dict[str, Any], deps: Deps, hypotheses: list[dict[str, Any]]) -> dict:
    parsed = PlanOut.model_validate(plan)
    return {
        "outcome": parsed.outcome,
        "actions": plan_actions(parsed, load_policy(deps.catalog_dir)),
        "rationale": parsed.rationale,
        "expected_effect": parsed.expected_effect,
        "risks": parsed.risks,
        "evidence_ids": parsed.evidence_ids,
        "hypothesis": hypotheses[0] if hypotheses else None,
    }


def to_update(stage: str, out: dict[str, Any], state: State, deps: Deps) -> dict[str, Any]:
    if stage == "triage":
        return {"triage": out}
    if stage == "investigate":
        return {"findings": out["findings"], "investigation": out}
    if stage == "root_cause":
        return {"hypotheses": _sorted_hypotheses(out["hypotheses"])}
    if stage == "confirm":
        return {
            "confirm_rounds": state.get("confirm_rounds", 0) + 1,
            "confirmations": [*(state.get("confirmations") or []), *out["checks"]],
        }
    if stage == "plan":
        return {"plan": _plan_state(out, deps, state.get("hypotheses") or [])}
    if stage == "single":
        single = SingleOut.model_validate(out)
        hypotheses = _sorted_hypotheses([h.model_dump(mode="json") for h in single.hypotheses])
        return {
            "triage": {
                "summary": single.summary,
                "affected_services": list(single.affected_services),
                "severity": single.severity,
            },
            "findings": out["findings"],
            "hypotheses": hypotheses,
            "plan": _plan_state(out["plan"], deps, hypotheses),
        }
    raise ValueError(stage)


def stage_node(stage: str, deps: Deps):
    system = prompts.load("system")
    prompt = prompts.load(stage)

    async def node(state: State) -> dict[str, Any]:
        iid = state["incident_id"]
        ctx = await deps.tool_context(state)
        model_name = deps.config.model(stage)

        async def record(type_: str, payload: dict[str, Any]) -> int:
            return await deps.record(iid, type_, payload)

        caller = Caller(
            deps.model_factory(stage, model_name),
            model_name,
            stage,
            prompt,
            record,
            deps.config,
            sleep=deps.sleep,
        )
        run = StageRun(stage, deps, state, ctx, caller, tools_for(stage, ctx))
        messages: list[BaseMessage] = [
            SystemMessage(f"{system.text}\n\n{prompt.text}"),
            HumanMessage(case_file(state, stage, deps.clock(), ctx.t0)),
        ]
        final = await run.graph().ainvoke(
            {"messages": messages, "steps": 0, "repairs": 0}, {"recursion_limit": 200}
        )
        update: dict[str, Any] = {
            "evidence": dict(ctx.evidence),
            "steps": (state.get("steps") or 0) + final.get("steps", 0),
            "llm_tokens": (state.get("llm_tokens") or 0) + caller.usage.total,
            "stage_error": final.get("error"),
        }
        if not final.get("error"):
            update |= to_update(stage, final["output"], state, deps)
        return update

    node.__name__ = stage
    return node
