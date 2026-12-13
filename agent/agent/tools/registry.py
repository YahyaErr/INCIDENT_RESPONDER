"""Which tools each stage gets. Fixed in code: nothing a tool returns can add a tool."""

from __future__ import annotations

from langchain_core.tools import BaseTool

from agent.tools import actions, alerts, catalog, changes, db, logs, metrics
from agent.tools.base import ToolContext, define

ALL = {
    name: (schema, impl)
    for module in (alerts, catalog, metrics, changes, logs, db, actions)
    for name, schema, impl in module.TOOLS
}

READS = [
    "get_active_alerts",
    "service_catalog",
    "read_runbook",
    "compare_windows",
    "query_metrics",
    "resource_usage",
    "container_status",
    "what_changed",
    "top_error_signatures",
    "search_logs",
    "get_trace",
    "db_sessions",
    "db_session_detail",
    "db_locks",
    "db_long_transactions",
    "queue_status",
    "cache_status",
]

STAGE_TOOLS: dict[str, list[str]] = {
    "triage": [
        "get_active_alerts",
        "service_catalog",
        "read_runbook",
        "compare_windows",
        "container_status",
        "what_changed",
    ],
    "investigate": READS,
    "root_cause": READS,
    "confirm": READS,
    "plan": [
        "service_catalog",
        "read_runbook",
        "what_changed",
        "container_status",
        "compare_windows",
        "db_sessions",
        "db_session_detail",
        "check_action",
    ],
    "single": [*READS, "check_action"],
    "postmortem": [],
}


def tools_for(stage: str, ctx: ToolContext) -> list[BaseTool]:
    return [define(ctx, name, *ALL[name]) for name in STAGE_TOOLS[stage]]
