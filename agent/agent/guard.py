"""The guard: code that decides whether a plan may be shown to a human at all.

Checks, in order (all problems are collected and sent back to the planner together):
  1. the plan has 1..POLICY max actions (4) and no action twice;
  2. the hypothesis it rests on has confidence >= POLICY_MIN_CONFIDENCE (0.7);
  3. each action is allowed by catalog/policy.yaml for its target (never_touch, actions per
     service, config keys with their types and ranges, replicas, known feature flags) - read
     from disk here, so nothing the model or a tool says can widen it;
  4. each action passes the executor's dry run for this incident (policy, rate limits, locks,
     live preconditions), the same checks the real call will make.
A refusal sets guard_reason and counts guard_retries; routing sends the plan back to planning
(at most MAX_GUARD_RETRIES times) and then escalates.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

import yaml

from agent.stages import Deps, load_policy
from agent.state import State
from agent.tools.actions import dry_run
from agent.tools.base import ToolError


def feature_flags(deps: Deps) -> set[str]:
    services = yaml.safe_load((deps.catalog_dir / "services.yaml").read_text()) or {}
    flags = set()
    for spec in (services.get("services") or {}).values():
        for flag in spec.get("feature_flags") or []:
            flags.add(flag["name"] if isinstance(flag, dict) else str(flag))
    return flags


def policy_problem(
    action: str, params: dict[str, Any], policy: dict, flags: set[str]
) -> str | None:
    """Why policy.yaml does not allow this action (None = allowed)."""
    service = params.get("service")
    if service is not None:
        if service in (policy.get("never_touch") or []):
            return f"{service} is never changed"
        allowed = ((policy.get("services") or {}).get(service) or {}).get("actions") or []
        if action not in allowed:
            return (
                f"{action} is not allowed for {service} (allowed: {', '.join(allowed) or 'none'})"
            )
    elif action != "toggle_flag" and action != "pg_terminate":
        return f"{action} needs a service"
    if action == "set_config":
        key, value = params.get("key"), params.get("value")
        spec = (policy.get("config_keys") or {}).get(key)
        if not spec:
            return f"config key {key} may not be changed"
        if service not in (spec.get("services") or []):
            return f"config key {key} may not be changed on {service}"
        kind = spec.get("type")
        if kind in ("int", "number"):
            if isinstance(value, bool) or not isinstance(value, int | float):
                return f"{key} needs a number"
            if kind == "int" and not isinstance(value, int):
                return f"{key} needs a whole number"
            low, high = spec.get("min"), spec.get("max")
            if (low is not None and value < low) or (high is not None and value > high):
                return f"{key} must be between {low} and {high}"
        elif kind == "enum" and value not in (spec.get("values") or []):
            return f"{key} must be one of {', '.join(spec.get('values') or [])}"
        elif kind == "url":
            url = urlparse(str(value))
            if (
                url.scheme not in (spec.get("schemes") or [])
                or url.hostname not in (spec.get("hosts") or [])
                or (url.port or 80) not in (spec.get("ports") or [])
            ):
                return f"{key} must point to an allowed host"
    if action == "scale":
        bounds = policy.get("replicas") or {}
        replicas = params.get("replicas")
        if not isinstance(replicas, int) or not bounds.get("min", 1) <= replicas <= bounds.get(
            "max", 1
        ):
            return f"replicas must be between {bounds.get('min')} and {bounds.get('max')}"
    if action == "toggle_flag" and params.get("flag") not in flags:
        return f"unknown feature flag {params.get('flag')}"
    return None


async def check_plan(state: State, deps: Deps) -> tuple[list[str], list[dict[str, Any]]]:
    plan = state.get("plan") or {}
    actions = plan.get("actions") or []
    cfg = deps.config
    problems: list[str] = []
    checks: list[dict[str, Any]] = []
    if not actions:
        problems.append("the plan has no actions")
    if len(actions) > cfg.max_actions:
        problems.append(f"{len(actions)} actions; at most {cfg.max_actions}")
    seen = set()
    for a in actions:
        key = json.dumps([a.get("action"), a.get("params")], sort_keys=True)
        if key in seen:
            problems.append(f"{a.get('action')} {a.get('params')} appears twice")
        seen.add(key)
    hypothesis = plan.get("hypothesis") or ((state.get("hypotheses") or [None])[0])
    confidence = float((hypothesis or {}).get("confidence") or 0)
    if confidence < cfg.min_confidence:
        problems.append(
            f"the root cause confidence is {confidence:.2f}, below {cfg.min_confidence}: "
            "gather evidence that raises or lowers it, or escalate"
        )
    policy = load_policy(deps.catalog_dir)
    flags = feature_flags(deps)
    ctx = await deps.tool_context(state)
    for i, a in enumerate(actions[: cfg.max_actions], 1):
        name, params = a.get("action"), a.get("params") or {}
        problem = policy_problem(name, params, policy, flags)
        check: dict[str, Any] = {"action": name, "params": params, "policy": problem or "ok"}
        if problem is None:
            try:
                status, reply = await dry_run(ctx, name, params)
            except ToolError as exc:
                status, reply = 0, {"reason": str(exc)}
            check["dry_run"] = {"status": status, "reason": reply.get("reason")}
            if status != 200:
                problem = f"executor dry run refused (HTTP {status}): {reply.get('reason')}"
        if problem:
            problems.append(f"action {i} ({name} {json.dumps(params, sort_keys=True)}): {problem}")
        checks.append(check)
    return problems, checks


def guard_node(deps: Deps):
    async def guard(state: State) -> dict[str, Any]:
        problems, checks = await check_plan(state, deps)
        retries = state.get("guard_retries", 0)
        passed = not problems
        await deps.record(
            state["incident_id"],
            "guard_decision",
            {
                "passed": passed,
                "problems": problems,
                "checks": checks,
                "retries_before": retries,
            },
        )
        if passed:
            return {"guard_reason": None}
        return {"guard_reason": "; ".join(problems)[:1500], "guard_retries": retries + 1}

    guard.__name__ = "guard"
    return guard
