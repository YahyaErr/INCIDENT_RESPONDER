"""catalog/policy.yaml: what the executor may change, and the limits. Validated by `make lint`:

    uv run --package executor python -m executor.policy [catalog_dir]

Loading checks the schema (unknown keys rejected) and cross-checks catalog/services.yaml
(services exist, flags exist, pool budget fits the baseline pools).
"""

import math
import sys
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

ACTIONS = ("restart", "rollback", "scale", "set_config", "toggle_flag", "pg_terminate")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServicePolicy(Strict):
    actions: list[Literal["restart", "rollback", "scale", "set_config"]]


class ConfigRule(Strict):
    type: Literal["int", "number", "url", "enum"]
    services: list[str]
    min: float | None = None
    max: float | None = None
    values: list[str] | None = None  # enum
    schemes: list[str] | None = None  # url
    hosts: list[str] | None = None  # url
    ports: list[int] | None = None  # url; omitted port means the scheme default
    description: str = ""

    @model_validator(mode="after")
    def _shape(self):
        if self.type in ("int", "number") and (self.min is None or self.max is None):
            raise ValueError("int/number rules need min and max")
        if self.type == "enum" and not self.values:
            raise ValueError("enum rules need values")
        if self.type == "url" and not (self.schemes and self.hosts):
            raise ValueError("url rules need schemes and hosts")
        return self


class RateLimit(Strict):
    max: int = Field(ge=1)
    window_seconds: int = Field(ge=1, le=86400)
    per: Literal["target", "action"] = "target"


class Replicas(Strict):
    min: int = Field(ge=1)
    max: int = Field(ge=1, le=6)


class PgTerminate(Strict):
    allowed_roles: list[str]
    protected_roles: list[str]
    protected_role_prefixes: list[str]
    protected_application_names: list[str]
    protected_application_prefixes: list[str]
    allowed_states: list[str]
    min_age_seconds: int = Field(ge=0)
    max_count: int = Field(ge=1, le=50)


class Policy(Strict):
    version: Literal[1]
    never_touch: list[str]
    services: dict[str, ServicePolicy]
    config_keys: dict[str, ConfigRule]
    replicas: Replicas
    rate_limits: dict[str, RateLimit]
    pg_terminate: PgTerminate
    health_wait_seconds: int = Field(ge=5, le=300)


class Catalog:
    """The policy plus the facts it needs from catalog/services.yaml."""

    def __init__(self, policy: Policy, services_yaml: dict) -> None:
        self.policy = policy
        self.services_yaml = services_yaml
        pg = services_yaml.get("postgres") or {}
        self.pool_budget: int = pg.get("pool_budget", 0)
        svc = services_yaml.get("services") or {}
        # service -> catalog DB_POOL_MAX (fallback when a container has no DB_POOL_MAX env)
        self.db_pool_max = {n: (s.get("db_pool") or {}).get("max", 0) for n, s in svc.items()}
        self.flag_owner = {
            f["name"]: name for name, s in svc.items() for f in s.get("feature_flags") or []
        }

    def allowed(self, service: str, action: str) -> bool:
        sp = self.policy.services.get(service)
        return sp is not None and action in sp.actions

    def db_services(self) -> list[str]:
        return [n for n, m in self.db_pool_max.items() if m]


def load(catalog_dir: str | Path) -> Catalog:
    d = Path(catalog_dir)
    policy = Policy.model_validate(yaml.safe_load((d / "policy.yaml").read_text()))
    services_yaml = yaml.safe_load((d / "services.yaml").read_text())
    cat = Catalog(policy, services_yaml)
    errors = cross_check(cat)
    if errors:
        raise ValueError("policy.yaml: " + "; ".join(errors))
    return cat


def cross_check(cat: Catalog) -> list[str]:
    p, sy = cat.policy, cat.services_yaml
    errors: list[str] = []
    known = set(sy.get("services") or {}) | set(sy.get("resources") or {}) | {"postgres"}
    for name in list(p.services) + p.never_touch:
        if name not in known:
            errors.append(f"{name}: not in services.yaml")
    for name in set(p.services) & set(p.never_touch):
        errors.append(f"{name}: in both services and never_touch")
    if "postgres" not in p.never_touch:
        errors.append("postgres must be in never_touch")
    deployable = set(sy.get("services") or {})
    for name, sp in p.services.items():
        for action in ("rollback", "scale", "set_config"):
            if action in sp.actions and name not in deployable:
                errors.append(f"{name}: {action} needs a deployer-managed service")
    for key, rule in p.config_keys.items():
        for name in rule.services:
            if not cat.allowed(name, "set_config"):
                errors.append(f"config {key}: {name} does not allow set_config")
        if rule.min is not None and rule.max is not None and rule.min > rule.max:
            errors.append(f"config {key}: min > max")
    for action in p.rate_limits:
        if action not in (*ACTIONS, "global"):
            errors.append(f"rate_limits: unknown action {action}")
    for action in ACTIONS:
        if action not in p.rate_limits:
            errors.append(f"rate_limits: missing {action}")
    if "global" not in p.rate_limits:
        errors.append("rate_limits: missing global")
    if p.replicas.min > p.replicas.max:
        errors.append("replicas: min > max")
    if not cat.pool_budget:
        errors.append("services.yaml postgres.pool_budget is missing")
    else:
        baseline = sum(cat.db_pool_max.values())
        if baseline > cat.pool_budget:
            errors.append(f"baseline pools ({baseline}) exceed pool_budget ({cat.pool_budget})")
        max_conn = (sy.get("postgres") or {}).get("max_connections", 0)
        if cat.pool_budget > max_conn:
            errors.append("pool_budget exceeds max_connections")
    if p.pg_terminate.min_age_seconds < 1:
        errors.append("pg_terminate.min_age_seconds must be at least 1")
    return errors


def check_config_value(rule: ConfigRule, value: Any) -> str:
    """Validate and normalise a set_config value; returns the string the deployer sets.
    Raises ValueError with a reason."""
    if isinstance(value, bool) or value is None:
        raise ValueError("value must be a string or a number")
    if rule.type == "int":
        if isinstance(value, float) and not value.is_integer():
            raise ValueError("value must be an integer")
        try:
            n = int(value) if not isinstance(value, str) else int(value.strip(), 10)
        except ValueError as exc:
            raise ValueError("value must be an integer") from exc
        if not rule.min <= n <= rule.max:
            raise ValueError(f"value must be between {rule.min:g} and {rule.max:g}")
        return str(n)
    if rule.type == "number":
        try:
            x = float(value)
        except ValueError as exc:
            raise ValueError("value must be a number") from exc
        if not math.isfinite(x) or not rule.min <= x <= rule.max:
            raise ValueError(f"value must be between {rule.min:g} and {rule.max:g}")
        return format(x, "g")
    if not isinstance(value, str):
        raise ValueError("value must be a string")
    if rule.type == "enum":
        if value not in rule.values:
            raise ValueError(f"value must be one of {rule.values}")
        return value
    # url
    if len(value) > 200 or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("invalid URL")
    try:
        u = urlsplit(value)
        port = u.port
    except ValueError as exc:
        raise ValueError("invalid URL") from exc
    if u.scheme not in rule.schemes:
        raise ValueError(f"URL scheme must be one of {rule.schemes}")
    if u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
        raise ValueError("URL must be scheme://host[:port] only")
    if u.hostname not in rule.hosts:
        raise ValueError(f"URL host must be one of {rule.hosts}")
    if rule.ports is not None and port is not None and port not in rule.ports:
        raise ValueError(f"URL port must be one of {rule.ports}")
    return value


def main(argv: list[str]) -> int:
    catalog_dir = argv[1] if len(argv) > 1 else "catalog"
    try:
        cat = load(catalog_dir)
    except Exception as exc:
        print(f"FAIL {catalog_dir}/policy.yaml: {exc}", file=sys.stderr)
        return 1
    p = cat.policy
    print(
        f"policy OK: {len(p.services)} services, {len(p.config_keys)} config keys, "
        f"never_touch={p.never_touch}, pool_budget={cat.pool_budget}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
