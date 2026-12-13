"""what_changed: the change history (deploys, config changes, scaling, feature flag changes)."""

from __future__ import annotations

import json
import re
from datetime import datetime

from pydantic import Field

from agent.tools.base import Args, ToolContext, ago, clock_text, gateway_get
from agent.tools.logs import fit
from agent.tools.vocab import AppService


class WhatChangedArgs(Args):
    window_minutes: int = Field(default=120, ge=5, le=1440)
    service: AppService | None = Field(default=None, description="One service (default: all).")


def _epoch(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


HEX_VERSION = re.compile(r"^(sha256:)?[0-9a-f]{40,}$")


def version_text(value) -> str:
    """Tags as they are; an image id (a deploy from compose, not a release) as its short id."""
    text = str(value)
    if HEX_VERSION.match(text):
        return "image " + text.removeprefix("sha256:")[:12]
    return text


def change_line(c: dict, now: float) -> str:
    t = _epoch(c.get("time"))
    when = f"{clock_text(t)} ({ago(now - t)} ago)" if t else str(c.get("time"))
    parts = [when, str(c.get("kind", "?")), str(c.get("service") or "-")]
    if c.get("from_version") or c.get("to_version"):
        parts.append(
            f"{version_text(c.get('from_version'))} -> {version_text(c.get('to_version'))}"
        )
    if c.get("replicas_from") is not None or c.get("replicas_to") is not None:
        parts.append(f"replicas {c.get('replicas_from')} -> {c.get('replicas_to')}")
    if c.get("config_diff"):
        parts.append(
            "config " + json.dumps(c["config_diff"], separators=(",", ":"), sort_keys=True)[:200]
        )
    if c.get("migrations"):
        parts.append("migrations " + ",".join(c["migrations"]))
    parts.append(f"by {c.get('actor')}")
    if c.get("status"):
        parts.append(f"[{c['status']}" + (f", {c['health']}]" if c.get("health") else "]"))
    if c.get("error"):
        parts.append(f"error: {str(c['error'])[:120]}")
    if c.get("message"):
        parts.append(f'"{str(c["message"])[:140]}"')
    return " ".join(parts)


async def what_changed(ctx: ToolContext, a: WhatChangedArgs) -> tuple[str, str]:
    """What changed recently, newest first: deploys (from/to version, release migrations),
    config changes (keys and masked values), scaling and feature flag changes, with actor,
    status and health. Line changes up with when the symptoms started."""
    params = {"since": f"{a.window_minutes}m"}
    if a.service:
        params["service"] = a.service
    query = "GET /changes?" + "&".join(f"{k}={v}" for k, v in params.items())
    body = await gateway_get(ctx, "/changes", params, query)
    now = ctx.now()
    changes = body.get("changes", [])
    if not changes:
        lines = [f"(no changes in the last {a.window_minutes}m)"]
    else:
        lines = [f"{len(changes)} changes in the last {a.window_minutes}m, newest first"]
        lines += fit([change_line(c, now) for c in changes], 1300)
    lines += [f"note: {n}" for n in body.get("notes", [])]
    return "\n".join(lines), query


TOOLS = [("what_changed", WhatChangedArgs, what_changed)]
