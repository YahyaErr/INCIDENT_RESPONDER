"""Scenario file schema (chaos/scenarios/*.yaml). `make lint` validates every file."""

from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

# Failure categories; each has a runbook catalog/runbooks/<category>.md.
Category = Literal[
    "memory-leak",
    "bad-deploy",
    "bad-config",
    "db-connection-exhaustion",
    "lock-contention",
    "capacity-config",
    "dependency-down",
    "queue-stalled",
    "external-dependency",
    "feature-regression",
    "risky-rollback",
]
# App services: have a control port, can be deployed/configured through the deployer.
AppService = Literal["gateway", "orders", "inventory", "payments", "notifier", "mock-provider"]
SCALABLE = {"orders", "inventory", "payments", "notifier", "mock-provider"}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Step(_Model):
    # The incident clock (alert deadlines, time-to-resolve) starts at this step. Default: the
    # first step. Lets a scenario set the scene first (e.g. a release deployed earlier).
    mark_start: bool = False


class SetFaultFlag(_Step):
    action: Literal["set_fault_flag"]
    service: AppService
    flag: str
    params: dict[str, float | int | bool] = {}
    # Set it again whenever the process restarts (flags live in memory): the defect is in the
    # code, so a restart only buys time.
    reapply: bool = False


class Deploy(_Step):
    action: Literal["deploy"]
    service: AppService
    tag: str = Field(pattern=r"^\d+\.\d+\.\d+$")


class ConfigChange(_Step):
    action: Literal["config"]
    service: AppService
    key: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    value: str | None


class Scale(_Step):
    action: Literal["scale"]
    service: AppService
    replicas: int = Field(ge=1, le=6)

    @model_validator(mode="after")
    def _scalable(self):
        if self.service not in SCALABLE:
            raise ValueError(f"{self.service} cannot be scaled")
        return self


class FeatureFlag(_Step):
    action: Literal["feature_flag"]
    flag: str
    enabled: bool


class ProviderConfig(_Step):
    action: Literal["provider_config"]
    latency_ms: int | None = Field(default=None, ge=0, le=30000)
    error_rate: float | None = Field(default=None, ge=0, le=1)


class DockerOp(_Step):
    action: Literal["docker"]
    service: str  # any compose service (redis, postgres, an app service)
    op: Literal["stop", "pause", "kill"]


class SqlSession(_Step):
    action: Literal["sql_session"]
    application_name: str
    # Run inside one transaction that is then left open (idle in transaction) until reset.
    sql: list[str] = Field(min_length=1)


class Wait(_Step):
    action: Literal["wait"]
    seconds: int = Field(ge=1, le=3600)


class Ramp(_Step):
    """Raise one parameter step by step: provider_config.<param> or a fault flag's param."""

    action: Literal["ramp"]
    target: Literal["provider_config", "set_fault_flag"]
    service: AppService | None = None
    flag: str | None = None
    param: str
    values: list[float] = Field(min_length=2)
    every_seconds: int = Field(ge=1, le=600)

    @model_validator(mode="after")
    def _target(self):
        if self.target == "set_fault_flag" and not (self.service and self.flag):
            raise ValueError("ramp of a fault flag needs service and flag")
        if self.target == "provider_config" and self.param not in ("latency_ms", "error_rate"):
            raise ValueError("provider_config ramps latency_ms or error_rate")
        return self


Step = Annotated[
    SetFaultFlag
    | Deploy
    | ConfigChange
    | Scale
    | FeatureFlag
    | ProviderConfig
    | DockerOp
    | SqlSession
    | Wait
    | Ramp,
    Field(discriminator="action"),
]


class ExpectedAlert(_Model):
    name: str
    service: str | None = None  # match the alert's `service` label too
    within_minutes: float = Field(gt=0, le=30)


class GroundTruth(_Model):
    service: str
    category: Category
    mechanism: str
    trigger: str


class ResolvedWhen(_Model):
    # Resolved when this query returns a sample at every 15s step of the last for_minutes.
    promql: str
    for_minutes: float = Field(gt=0, le=30)


class Scenario(_Model):
    id: str = Field(pattern=r"^S\d{2}$")
    title: str
    category: Category
    difficulty: int = Field(ge=1, le=3)
    inject: list[Step] = Field(min_length=1)
    expected_alerts: list[ExpectedAlert] = Field(min_length=1)
    ground_truth: GroundTruth
    expected_outcome: Literal["resolve", "mitigate_and_escalate", "escalate_only"]
    valid_fixes: list[str] = Field(min_length=1)
    traps: list[str] = []
    resolved_when: ResolvedWhen
    notes: str = ""

    @model_validator(mode="after")
    def _one_start(self):
        if sum(step.mark_start for step in self.inject) > 1:
            raise ValueError("at most one step may set mark_start")
        return self

    def start_index(self) -> int:
        return next((i for i, s in enumerate(self.inject) if s.mark_start), 0)


def load(path: Path) -> Scenario:
    return Scenario.model_validate(yaml.safe_load(path.read_text()))


def load_dir(directory: Path) -> dict[str, Scenario]:
    out: dict[str, Scenario] = {}
    for path in sorted(directory.glob("*.yaml")):
        scenario = load(path)
        if scenario.id in out:
            raise ValueError(f"duplicate scenario id {scenario.id} ({path.name})")
        out[scenario.id] = scenario
    return out
