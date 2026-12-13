"""execute: run the approved actions, in order, each with its own human-signed token.

POST {EXECUTOR_URL}/actions/<action> with Authorization: Bearer <token> and X-Responder-Id
agent-<mode>. The executor checks the signature, the params hash, single use, policy, rate limits,
locks and live preconditions again; the agent only forwards what the human approved. The first
failure stops the rest. Tokens leave the state after this node (they are single use anyway).
A crash between a call and its event means a re-run gets 409 (token used): recorded as a
failure, so the incident escalates rather than doing anything twice.
"""

from __future__ import annotations

from typing import Any

import httpx

from agent.stages import Deps
from agent.state import State


async def run_action(deps: Deps, iid: str, action: dict[str, Any], token: str) -> dict[str, Any]:
    name, params = action["action"], action.get("params") or {}
    result: dict[str, Any] = {"action": name, "params": params}
    try:
        response = await deps.executor.post(
            f"/actions/{name}",
            json={"incident_id": iid, **params},
            headers={
                "Authorization": f"Bearer {token}",
                "X-Responder-Id": deps.config.responder_id,
            },
        )
    except httpx.HTTPError as exc:
        return result | {"ok": False, "status": 0, "reason": f"executor unreachable: {exc!r}"[:300]}
    try:
        reply = response.json()
    except ValueError:
        reply = {"reason": response.text[:300]}
    return result | {
        "ok": response.status_code == 200 and reply.get("decision") == "executed",
        "status": response.status_code,
        "decision": reply.get("decision"),
        "reason": reply.get("reason"),
        "audit_id": reply.get("audit_id"),
        "result": reply.get("result"),
    }


def execute_node(deps: Deps):
    async def execute(state: State) -> dict[str, Any]:
        iid = state["incident_id"]
        actions = (state.get("plan") or {}).get("actions") or []
        tokens = list(state.get("tokens") or [])
        results: list[dict[str, Any]] = []
        if len(tokens) != len(actions):
            reason = f"{len(tokens)} tokens for {len(actions)} actions"
            results.append({"action": "-", "ok": False, "reason": reason})
        else:
            for action, token in zip(actions, tokens, strict=True):
                result = await run_action(deps, iid, action, token)
                await deps.record(
                    iid, "action_result", {"proposal_id": state.get("proposal_id"), **result}
                )
                results.append(result)
                if not result["ok"]:
                    break
        return {
            "execution": results,
            "tokens": [],
            "fix_attempts": state.get("fix_attempts", 0) + 1,
        }

    execute.__name__ = "execute"
    return execute
