"""Catalog tools: service_catalog and read_runbook, read from the read-only catalog/ mount."""

from __future__ import annotations

from functools import cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field

from agent.tools.base import Args, ToolContext, ToolError
from agent.tools.vocab import Component, Runbook

PART_CHARS = 1300


@cache
def _load(path: Path, mtime: float) -> Any:
    return yaml.safe_load(path.read_text())


def load_yaml(ctx: ToolContext, name: str) -> Any:
    path = ctx.catalog_dir / name
    try:
        return _load(path, path.stat().st_mtime)
    except (OSError, yaml.YAMLError) as exc:
        msg = f"cannot read catalog/{name}: {type(exc).__name__}"
        raise ToolError(msg, f"catalog/{name}") from exc


def _join(items) -> str:
    if not items:
        return "-"
    return ",".join(str(i.get("name", i)) if isinstance(i, dict) else str(i) for i in items)


def escalation_for(esc: dict[str, Any], service: str) -> tuple[str, list[str]] | None:
    for team, spec in (esc.get("teams") or {}).items():
        if service in (spec.get("services") or []):
            return team, list(spec.get("escalate_when") or [])
    for team in ("on-call-db", "platform"):
        spec = esc.get(team) or {}
        if service in (spec.get("covers") or []):
            return team, list(spec.get("escalate_when") or [])
    return None


class CatalogArgs(Args):
    service: Component | None = Field(
        default=None, description="One service or resource; omit for an overview of all."
    )


async def service_catalog(ctx: ToolContext, a: CatalogArgs) -> tuple[str, str]:
    """The service catalog: without a service, every service with kind, owner, dependencies and
    DB pool; with one, its full entry (dependencies, callers, pool, feature flags, critical
    routes, notes), its SLO, which executor actions and config keys are allowed for it, and who
    to escalate to and when."""
    services = load_yaml(ctx, "services.yaml")
    slos = load_yaml(ctx, "slos.yaml")
    policy = load_yaml(ctx, "policy.yaml")
    esc = load_yaml(ctx, "escalation.yaml")
    apps = services.get("services") or {}
    if a.service is None:
        query = "catalog/services.yaml (overview)"
        lines = []
        for name, s in apps.items():
            pool = (s.get("db_pool") or {}).get("max")
            lines.append(
                f"{name} ({s.get('kind')}, {s.get('owner')}): depends on "
                f"{_join(s.get('depends_on'))}; called by {_join(s.get('called_by'))}; "
                f"db pool max {pool if pool is not None else '-'}; "
                f"feature flags {_join(s.get('feature_flags'))}"
            )
        pg = services.get("postgres") or {}
        lines.append(
            f"postgres: max_connections {pg.get('max_connections')}, app pools at most "
            f"{pg.get('app_pool_max_total')}, pool_budget {pg.get('pool_budget')}; used by "
            f"{_join((services.get('resources') or {}).get('postgres', {}).get('used_by'))}"
        )
        redis = (services.get("resources") or {}).get("redis") or {}
        lines.append(f"redis: used by {_join(redis.get('used_by'))}")
        return "\n".join(lines), query

    svc = a.service
    query = (
        f"catalog/services.yaml[{svc}], slos.yaml[services.{svc}], policy.yaml[{svc}], "
        f"escalation.yaml"
    )
    lines = []
    if svc in apps:
        s = apps[svc]
        lines.append(f"{svc}: kind {s.get('kind')}, owner {s.get('owner')}")
        lines.append(
            f"depends on {_join(s.get('depends_on'))}; called by {_join(s.get('called_by'))}"
        )
        lines.append(
            f"db pool {s.get('db_pool') or '-'}; feature flags {_join(s.get('feature_flags'))}"
        )
        lines.append(f"critical routes {_join(s.get('critical_routes'))}")
        if s.get("notes"):
            lines.append("notes: " + " ".join(str(s["notes"]).split()))
    else:
        r = (services.get("resources") or {}).get(svc) or {}
        lines.append(f"{svc}: used by {_join(r.get('used_by'))}")
        for role, text in (r.get("roles") or {}).items():
            lines.append(f"  {role}: {text}")
        if svc == "postgres":
            pg = services.get("postgres") or {}
            lines.append(
                "settings: " + ", ".join(f"{k} {v}" for k, v in pg.items() if k != "app_role")
            )
        if r.get("on_failure"):
            lines.append("on failure: " + " ".join(str(r["on_failure"]).split()))
    slo = (slos.get("services") or {}).get(svc)
    if slo:
        lines.append("SLO: " + ", ".join(f"{k} {v}" for k, v in slo.items()))
    if svc in (policy.get("never_touch") or []):
        lines.append("executor: never changed by the executor (no actions)")
    else:
        actions = ((policy.get("services") or {}).get(svc) or {}).get("actions") or []
        keys = [
            k
            for k, spec in (policy.get("config_keys") or {}).items()
            if svc in (spec.get("services") or [])
        ]
        lines.append(f"executor actions: {_join(actions)}; config keys: {_join(keys)}")
        flags = (apps.get(svc) or {}).get("feature_flags") or []
        if flags:
            lines.append(f"toggle_flag flags: {_join(flags)}")
    found = escalation_for(esc, svc)
    if found:
        team, when = found
        lines.append(f"escalate to {team} when: " + "; ".join(when))
    return "\n".join(lines), query


class RunbookArgs(Args):
    name: Runbook = Field(description="A failure category, or index for the symptom table.")
    part: int = Field(default=1, ge=1, le=5, description="Long runbooks come in parts.")


def split_parts(text: str, size: int = PART_CHARS) -> list[str]:
    parts, current = [], ""
    for block in text.strip().split("\n\n"):
        while len(block) > size:
            if current:
                parts.append(current)
                current = ""
            parts.append(block[:size])
            block = block[size:]
        if current and len(current) + 2 + len(block) > size:
            parts.append(current)
            current = block
        else:
            current = f"{current}\n\n{block}" if current else block
    if current:
        parts.append(current)
    return parts or [""]


async def read_runbook(ctx: ToolContext, a: RunbookArgs) -> tuple[str, str]:
    """A runbook for one failure category (signs, how to investigate, how to mitigate, when to
    escalate), or the index that maps alert symptoms to categories. Runbooks are general
    guidance, not a diagnosis."""
    rel = "runbooks/README.md" if a.name == "index" else f"runbooks/{a.name}.md"
    query = f"catalog/{rel}"
    try:
        text = (ctx.catalog_dir / rel).read_text()
    except OSError as exc:
        raise ToolError(f"cannot read catalog/{rel}: {type(exc).__name__}", query) from exc
    parts = split_parts(text)
    if a.part > len(parts):
        raise ToolError(f"{a.name} has {len(parts)} part(s)", query)
    head = f"part {a.part} of {len(parts)}" + (
        f" (read_runbook name={a.name} part={a.part + 1} for more)" if a.part < len(parts) else ""
    )
    return f"{head}\n{parts[a.part - 1]}", f"{query} part {a.part}"


TOOLS = [
    ("service_catalog", CatalogArgs, service_catalog),
    ("read_runbook", RunbookArgs, read_runbook),
]
