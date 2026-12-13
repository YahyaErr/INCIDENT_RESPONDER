"""Agent metrics, served with the common ones on the internal port 9000 (docs/metrics.md)."""

from prometheus_client import Counter, Gauge, Histogram

from common.metrics import SERVICE

INCIDENTS = Counter(
    "agent_incidents_total", "Incidents closed by the agent, by outcome", ["service", "outcome"]
)
STAGE_DURATION = Histogram(
    "agent_stage_duration_seconds",
    "Time spent in each graph node",
    ["service", "stage"],
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200, 2400),
)
TOOL_CALLS = Counter(
    "agent_tool_calls_total",
    "Tool calls by tool and result (ok/error)",
    ["service", "tool", "result"],
)
LLM_TOKENS = Counter(
    "agent_llm_tokens_total",
    "Model tokens by stage and kind (input/output)",
    ["service", "stage", "kind"],
)
LLM_ERRORS = Counter(
    "agent_llm_errors_total",
    "Failed model calls (each attempt) by stage and error type",
    ["service", "stage", "error"],
)
OPEN_INCIDENTS = Gauge(
    "agent_open_incidents", "Incidents not closed (open, waiting, queued)", ["service"]
)


def label() -> str:
    return SERVICE
