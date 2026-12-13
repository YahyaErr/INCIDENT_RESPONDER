"""Closed vocabularies for tool arguments (enums in the tool schemas).

A test checks them against catalog/services.yaml, catalog/runbooks/ and catalog/policy.yaml, so
the model can only name things that exist.
"""

from typing import Literal

AppService = Literal["gateway", "orders", "inventory", "payments", "notifier", "mock-provider"]
Component = Literal[
    "gateway", "orders", "inventory", "payments", "notifier", "mock-provider", "postgres", "redis"
]
Runbook = Literal[
    "index",
    "bad-config",
    "bad-deploy",
    "capacity-config",
    "db-connection-exhaustion",
    "dependency-down",
    "external-dependency",
    "feature-regression",
    "lock-contention",
    "memory-leak",
    "queue-stalled",
    "risky-rollback",
]
Category = Literal[
    "bad-config",
    "bad-deploy",
    "capacity-config",
    "db-connection-exhaustion",
    "dependency-down",
    "external-dependency",
    "feature-regression",
    "lock-contention",
    "memory-leak",
    "queue-stalled",
    "risky-rollback",
]
Action = Literal["restart", "rollback", "scale", "set_config", "toggle_flag", "pg_terminate"]

APP_SERVICES: tuple[str, ...] = AppService.__args__
COMPONENTS: tuple[str, ...] = Component.__args__
RUNBOOKS: tuple[str, ...] = Runbook.__args__
CATEGORIES: tuple[str, ...] = Category.__args__
ACTIONS: tuple[str, ...] = Action.__args__
