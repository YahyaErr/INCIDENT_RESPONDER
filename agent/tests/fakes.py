"""Test doubles: a scripted chat model (tool calls, answers, failures), a read gateway and an
executor that answer like the real ones, and Deps wired to them."""

from __future__ import annotations

import json
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from agent.config import Config, StageLimits
from agent.stages import Deps

CATALOG = Path(__file__).resolve().parents[2] / "catalog"
NOW = 1_797_000_000.0  # 2026-12-12T...; the clock the tools see
USAGE = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}


# --------------------------------------------------------------------------- model script ---


@dataclass
class Tool:
    """A model step that asks for tool calls: Tool(("db_sessions", {}), ("what_changed", {...}))."""

    calls: tuple[tuple[str, dict], ...]

    def __init__(self, *calls: tuple[str, dict]):
        self.calls = calls


@dataclass
class Say:
    """A model step without tool calls (the model is ready to answer)."""

    text: str = "ready to answer"


@dataclass
class Answer:
    """A structured answer: a dict (validated against the stage schema) or raw text."""

    value: dict | str


@dataclass
class Fail:
    exc: BaseException


class TransientError(Exception):
    """Looks like a 503 to llm.transient()."""


@dataclass
class FakeLLM:
    """Scripted per stage. Steps and answers are taken in order from the stage's queue; an empty
    queue answers a step with Say() and fails an answer (the test forgot to script it)."""

    script: dict[str, list] = field(default_factory=dict)
    seen: dict[str, list] = field(default_factory=lambda: defaultdict(list))

    def __post_init__(self):
        self.queues = {stage: deque(items) for stage, items in self.script.items()}
        self.counter = 0

    def factory(self, stage: str, model: str) -> FakeChat:
        return FakeChat(self, stage)

    def take(self, stage: str):
        queue = self.queues.setdefault(stage, deque())
        return queue.popleft() if queue else None

    def remaining(self) -> dict[str, int]:
        return {k: len(v) for k, v in self.queues.items() if v}


# A valid narrative: event #1 (the first alert) exists in every incident.
NARRATIVE = {
    "title": "Errors on one service",
    "summary": "An alert fired [#1] and the agent handled it.",
    "impact": "Some requests failed [#1].",
    "root_cause": "Not established beyond the alert [#1].",
    "went_well": ["The alert fired [#1]."],
    "went_wrong": [],
    "action_items": ["team-payments: review the release process."],
}


class _Runnable:
    def __init__(self, fn):
        self.fn = fn

    async def ainvoke(self, messages, *args, **kwargs):
        return await self.fn(messages)


class FakeChat:
    def __init__(self, llm: FakeLLM, stage: str):
        self.llm, self.stage = llm, stage

    def bind_tools(self, tools):
        names = {t.name for t in tools}

        async def step(messages):
            self.llm.seen[self.stage].append(messages)
            item = self.llm.take(self.stage)
            if item is None:
                item = Say()
            if isinstance(item, Fail):
                raise item.exc
            if isinstance(item, Tool):
                calls = []
                for name, args in item.calls:
                    assert name in names or name.startswith("nope"), (self.stage, name, names)
                    self.llm.counter += 1
                    calls.append({"name": name, "args": args, "id": f"c{self.llm.counter}"})
                return AIMessage(content="", tool_calls=calls, usage_metadata=dict(USAGE))
            if isinstance(item, Say):
                return AIMessage(content=item.text, usage_metadata=dict(USAGE))
            raise AssertionError(f"{self.stage}: expected a step, script has {item!r}")

        return _Runnable(step)

    async def ainvoke(self, messages):  # model without tools (stages with none)
        return await self.bind_tools([]).ainvoke(messages)

    def with_structured_output(self, schema, method=None, include_raw=False):
        async def answer(messages):
            self.llm.seen[self.stage].append(messages)
            item = self.llm.take(self.stage)
            if item is None and self.stage == "postmortem":
                item = Answer(NARRATIVE)  # tests about other stages need not script it
            if isinstance(item, Fail):
                raise item.exc
            if not isinstance(item, Answer):
                raise AssertionError(f"{self.stage}: expected an answer, script has {item!r}")
            text = item.value if isinstance(item.value, str) else json.dumps(item.value)
            raw = AIMessage(content=text, usage_metadata=dict(USAGE))
            try:
                parsed, error = schema.model_validate_json(text), None
            except ValidationError as exc:
                parsed, error = None, exc
            return {"raw": raw, "parsed": parsed, "parsing_error": error}

        return _Runnable(answer)


# ------------------------------------------------------------------ gateway and executor ---


@dataclass
class FakeSystem:
    """Answers gateway and executor requests. `errors` is the error ratio the metrics show;
    tests change it to make verification pass or fail."""

    errors: float = 0.2
    latency: float = 0.05
    firing: list[dict] = field(default_factory=list)
    refuse: dict[str, tuple[int, str]] = field(default_factory=dict)  # action -> (status, reason)
    fail_actions: set[str] = field(default_factory=set)
    # what an executed action changes, e.g. {"rollback": {"errors": 0.0}}; empty = no effect
    fixes: dict[str, dict[str, Any]] = field(default_factory=dict)
    crash_once: set[str] = field(default_factory=set)  # actions whose first call "kills" us
    requests: list[httpx.Request] = field(default_factory=list)
    executed: list[dict] = field(default_factory=list)

    def gateway(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, q = request.url.path, request.url.params
        if path.startswith("/prom/"):
            query = q.get("query", "")
            if query.startswith("ALERTS"):
                result = [
                    {
                        "metric": {"__name__": "ALERTS", "alertstate": "firing", **a},
                        "value": [NOW, "1"],
                    }
                    for a in self.firing
                ]
                return _vector(result)
            if "error_ratio" in query:
                value = self.errors
            elif "latency" in query:
                value = self.latency
            else:
                value = 1.0
            metric = {"service": "payments"}
            if path.endswith("query_range"):
                start, end = float(q["start"]), float(q["end"])
                values = [[start + i * (end - start) / 10, str(value)] for i in range(11)]
                return _data("matrix", [{"metric": metric, "values": values}])
            return _vector([{"metric": metric, "value": [NOW, str(value)]}])
        if path.startswith("/loki/") and "step" in q:  # a metric query (count_over_time)
            start = float(q["start"]) / 1e9
            values = [[start + 60, "3"], [start + 120, "5"]]
            return _data("matrix", [{"metric": {"service": "payments"}, "values": values}])
        if path.startswith("/loki/"):
            line = json.dumps({"level": "error", "msg": "POST /refund failed", "version": "1.0.1",
                               "error": {"type": "KeyError", "message": "'x'"}})  # fmt: skip
            stream = {"stream": {"service": "payments"}, "values": [[str(int(NOW * 1e9)), line]]}
            return _data("streams", [stream])
        if path == "/changes":
            return httpx.Response(200, json={"changes": [{
                "time": "2026-12-12T09:58:00+00:00", "kind": "deploy", "service": "payments",
                "from_version": "1.0.0", "to_version": "1.0.1", "actor": "ci-pipeline",
                "status": "succeeded", "health": "healthy", "message": "payments: release 1.0.1",
            }], "notes": []})  # fmt: skip
        if path == "/db/sessions":
            return httpx.Response(200, json={"total": 8, "groups": []})
        return httpx.Response(200, json={})

    def executor(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        action = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        dry = request.url.params.get("dry_run") == "true"
        if action in self.refuse:
            status, reason = self.refuse[action]
            return httpx.Response(status, json={"decision": "refused", "reason": reason})
        if dry:
            return httpx.Response(200, json={"decision": "dry_run", "reason": "checks 4-6 passed",
                                             "checks": {}, "params_hash": "h"})  # fmt: skip
        if action in self.crash_once:
            self.crash_once.discard(action)
            raise RuntimeError("process killed")
        self.executed.append({"action": action, "body": body,
                              "token": request.headers.get("authorization"),
                              "responder": request.headers.get("x-responder-id")})  # fmt: skip
        if action in self.fail_actions:
            return httpx.Response(500, json={"decision": "failed", "reason": "target not healthy"})
        for name, value in self.fixes.get(action, {}).items():
            setattr(self, name, value)
        return httpx.Response(200, json={"decision": "executed", "reason": "done", "audit_id": 7})


def _data(kind: str, result: list) -> httpx.Response:
    return httpx.Response(
        200, json={"status": "success", "data": {"resultType": kind, "result": result}}
    )


def _vector(result: list) -> httpx.Response:
    return _data("vector", result)


FAST = {
    name: StageLimits(steps, 600, 100_000)
    for name, steps in {
        "triage": 5,
        "investigate": 15,
        "root_cause": 6,
        "confirm": 6,
        "plan": 5,
        "single": 25,
        "postmortem": 0,
    }.items()  # fmt: skip
}


@dataclass
class Clock:
    """Time for tools and verification; sleeping moves it forward instantly."""

    now: float = NOW

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


def make_deps(store, llm: FakeLLM, system: FakeSystem, clock=None, **config) -> Deps:
    clock = clock or Clock()

    cfg = Config(limits={**FAST, **config.pop("limits", {})}, llm_backoff_s=0, **config)
    return Deps(
        store=store,
        config=cfg,
        catalog_dir=CATALOG,
        gateway=httpx.AsyncClient(
            base_url="http://read-gateway:8080", transport=httpx.MockTransport(system.gateway)
        ),
        executor=httpx.AsyncClient(
            base_url="http://executor:8092", transport=httpx.MockTransport(system.executor)
        ),
        model_factory=llm.factory,
        clock=clock,
        sleep=clock.sleep,
    )


def plan_answer(*actions: dict, outcome: str = "resolve", evidence=("E1",)) -> Answer:
    return Answer({
        "outcome": outcome,
        "actions": [{"why": "roll back the release", **a} for a in actions],
        "rationale": "the release broke refunds",
        "expected_effect": "errors stop",
        "risks": "none known",
        "evidence_ids": list(evidence),
    })  # fmt: skip


def hypothesis(service="payments", category="bad-deploy", confidence=0.9, evidence=("E1",)) -> dict:
    return {
        "service": service,
        "category": category,
        "mechanism": "the release reads a missing column",
        "trigger": "deploy of payments 1.0.1",
        "confidence": confidence,
        "supporting_evidence": list(evidence),
        "contradicting_evidence": [],
        "discriminating_check": "errors only in 1.0.1",
    }


TRIAGE = Answer({
    "summary": "payments refunds fail since a deploy",
    "affected_services": ["payments", "gateway"],
    "severity": "critical",
    "symptoms": [{"statement": "5xx on payments", "evidence_ids": ["E1"]}],
    "suspected_categories": ["bad-deploy"],
    "first_questions": ["which version logs the errors?"],
})  # fmt: skip
INVESTIGATE = Answer({
    "findings": [{"statement": "errors started after 1.0.1", "evidence_ids": ["E1", "E2"]}],
    "timeline": [],
    "ruled_out": [],
    "open_questions": [],
})  # fmt: skip
ROLLBACK = {"action": "rollback", "service": "payments", "tag": "1.0.0"}


def staged_script(**overrides) -> dict[str, list]:
    """A clean staged run: triage reads alerts + changes (E1, E2), investigate reads error
    signatures (E3), root cause is confident, the plan rolls payments back."""
    script = {
        "triage": [
            Tool(("get_active_alerts", {}), ("what_changed", {"window_minutes": 60})),
            Say(),
            TRIAGE,
        ],
        "investigate": [
            Tool(("top_error_signatures", {"service": "payments"})),
            Say(),
            INVESTIGATE,
        ],
        "root_cause": [Say(), Answer({"hypotheses": [hypothesis(evidence=("E2", "E3"))]})],
        "plan": [
            Tool(
                (
                    "check_action",
                    {
                        "action": "rollback",
                        "params_json": '{"service": "payments", "tag": "1.0.0"}',
                    },
                )
            ),
            Say(),
            plan_answer(ROLLBACK, evidence=("E2", "E4")),
        ],  # fmt: skip
    }
    script.update(overrides)
    return script
