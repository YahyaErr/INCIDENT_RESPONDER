"""Request bodies (step 4 of the gate): unknown fields are rejected (extra="forbid")."""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

IncidentId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
Service = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
Tag = Annotated[str, StringConstraints(pattern=r"^\d+\.\d+\.\d+$")]
ConfigKey = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")]
FlagName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
AppName = Annotated[str, StringConstraints(pattern=r"^[\w .:()/-]{1,64}$")]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    incident_id: IncidentId


class Restart(Body):
    service: Service


class Rollback(Body):
    service: Service
    tag: Tag


class Scale(Body):
    service: Service
    replicas: int = Field(ge=1, le=6)


class SetConfig(Body):
    service: Service
    key: ConfigKey
    value: str | int | float


class ToggleFlag(Body):
    flag: FlagName
    enabled: bool


class TerminateFilter(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    application_name: AppName
    state: str = Field(max_length=40)
    min_age_seconds: int = Field(ge=0, le=86400)
    max_count: int = Field(ge=1, le=50)


class PgTerminate(Body):
    """Either one session (pid + the identity it must still have) or a filter."""

    pid: int | None = Field(default=None, ge=1)
    expected_application_name: AppName | None = None
    expected_backend_start: str | None = Field(default=None, max_length=40)
    filter: TerminateFilter | None = None

    @model_validator(mode="after")
    def _one_mode(self):
        pid_mode = [self.pid, self.expected_application_name, self.expected_backend_start]
        if self.filter is not None:
            if any(v is not None for v in pid_mode):
                raise ValueError("give either pid fields or filter, not both")
        elif any(v is None for v in pid_mode):
            raise ValueError(
                "pid mode needs pid, expected_application_name and expected_backend_start"
            )
        else:
            try:
                started = datetime.fromisoformat(self.expected_backend_start)
            except ValueError as exc:
                raise ValueError("expected_backend_start must be an ISO-8601 timestamp") from exc
            if started.tzinfo is None:
                raise ValueError("expected_backend_start needs a timezone offset")
        return self


MODELS: dict[str, type[Body]] = {
    "restart": Restart,
    "rollback": Rollback,
    "scale": Scale,
    "set_config": SetConfig,
    "toggle_flag": ToggleFlag,
    "pg_terminate": PgTerminate,
}
