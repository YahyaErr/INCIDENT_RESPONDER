"""Knobs the code enforces: models per stage, limits, timeouts. Read from the environment by
main.py (AgentSettings); tests build Config directly with small values."""

from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_MODEL = "gemini-3.6-flash"


@dataclass(frozen=True)
class StageLimits:
    steps: int  # model calls with tools
    seconds: float  # wall clock for the whole stage
    tokens: int  # model tokens for the whole stage


DEFAULT_LIMITS: dict[str, StageLimits] = {
    "triage": StageLimits(5, 900, 120_000),
    "investigate": StageLimits(15, 2400, 400_000),
    "root_cause": StageLimits(6, 1200, 200_000),
    "confirm": StageLimits(6, 1200, 200_000),
    "plan": StageLimits(5, 900, 150_000),
    "single": StageLimits(25, 3600, 600_000),
    "postmortem": StageLimits(0, 900, 100_000),
}

# Which MODEL_* variable a stage uses.
MODEL_VARS = {
    "triage": "MODEL_TRIAGE",
    "investigate": "MODEL_INVESTIGATE",
    "root_cause": "MODEL_ROOT_CAUSE",
    "confirm": "MODEL_ROOT_CAUSE",
    "plan": "MODEL_PLAN",
    "single": "MODEL_INVESTIGATE",
    "postmortem": "MODEL_POSTMORTEM",
}


@dataclass(frozen=True)
class Config:
    models: dict[str, str] = field(default_factory=lambda: dict.fromkeys(MODEL_VARS, DEFAULT_MODEL))
    limits: dict[str, StageLimits] = field(default_factory=lambda: dict(DEFAULT_LIMITS))
    max_incident_tokens: int = 1_500_000
    llm_timeout_s: float = 180
    llm_retries: int = 4  # attempts after the first, on 429/5xx/timeouts (5, 10, 20, 40 s)
    llm_backoff_s: float = 5
    max_tool_calls_per_step: int = 8
    min_confidence: float = 0.7  # POLICY_MIN_CONFIDENCE
    max_actions: int = 4
    verify_interval_s: float = 15
    verify_hold_s: float = 180  # VERIFY_HOLD_MIN
    verify_timeout_s: float = 600  # VERIFY_TIMEOUT_MIN
    responder_id: str = "agent-staged"

    def model(self, stage: str) -> str:
        return self.models.get(stage) or DEFAULT_MODEL
