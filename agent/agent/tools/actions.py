"""check_action: ask the executor whether an action would be allowed (dry run, changes nothing).

POST {EXECUTOR_URL}/actions/<action>?dry_run=true with this incident's id. A refusal is a normal
result (with an evidence id): it says why the executor would refuse. Only the guard and the
execute node (code, Part D) ever send real actions, and only with human-approved tokens.
"""

from __future__ import annotations

import json

import httpx
from pydantic import Field

from agent.tools.base import Args, ToolContext, ToolError
from agent.tools.vocab import Action


async def dry_run(ctx: ToolContext, action: str, params: dict) -> tuple[int, dict]:
    body = {"incident_id": ctx.incident_id, **params}
    query = f"POST /actions/{action}?dry_run=true {json.dumps(params, sort_keys=True)}"
    try:
        response = await ctx.executor.post(
            f"/actions/{action}",
            params={"dry_run": "true"},
            json=body,
            headers={"X-Responder-Id": ctx.responder_id},
        )
    except httpx.TimeoutException as exc:
        raise ToolError("the executor timed out", query) from exc
    except httpx.HTTPError as exc:
        raise ToolError(f"executor unreachable ({type(exc).__name__})", query) from exc
    try:
        reply = response.json()
    except ValueError as exc:
        raise ToolError(f"HTTP {response.status_code}: not JSON", query) from exc
    if not isinstance(reply, dict):
        raise ToolError(f"HTTP {response.status_code}: unexpected reply", query)
    return response.status_code, reply


class CheckActionArgs(Args):
    action: Action
    params_json: str = Field(
        max_length=2000,
        description=(
            "The action parameters as a JSON object, without incident_id, e.g. "
            '{"service": "orders", "tag": "1.0.0"} for rollback.'
        ),
    )


def parse_params(text: str) -> dict:
    try:
        params = json.loads(text)
    except ValueError as exc:
        raise ToolError(f"params_json is not valid JSON: {exc}") from exc
    if not isinstance(params, dict):
        raise ToolError("params_json must be a JSON object")
    if "incident_id" in params:
        raise ToolError("leave incident_id out: the current incident is used")
    return params


async def check_action(ctx: ToolContext, a: CheckActionArgs) -> tuple[str, str]:
    """Ask the action executor whether an action would be allowed right now (a dry run: policy,
    rate limits, locks and live preconditions are checked, nothing changes). Actions: restart
    {service}, rollback {service, tag}, scale {service, replicas}, set_config {service, key,
    value}, toggle_flag {flag, enabled}, pg_terminate {pid, expected_application_name,
    expected_backend_start} or {filter: {application_name, state, min_age_seconds, max_count}}."""
    params = parse_params(a.params_json)
    query = f"POST /actions/{a.action}?dry_run=true {json.dumps(params, sort_keys=True)}"
    status, reply = await dry_run(ctx, a.action, params)
    verdict = "would be allowed" if status == 200 else f"would be refused (HTTP {status})"
    lines = [f"{a.action} {json.dumps(params, sort_keys=True)}: {verdict}"]
    if reply.get("reason"):
        lines.append(f"reason: {reply['reason']}")
    for key in ("detail", "checks", "rate"):
        if reply.get(key) is not None:
            lines.append(f"{key}: {json.dumps(reply[key], separators=(',', ':'), default=str)}")
    return "\n".join(lines), query


TOOLS = [("check_action", CheckActionArgs, check_action)]
