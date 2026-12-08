import copy

import pytest
import yaml
from pydantic import ValidationError

from executor import models as m
from executor.actions import Refuse, policy_check
from executor.policy import Catalog, Policy, check_config_value, cross_check, load

from .conftest import CATALOG


@pytest.fixture(scope="module")
def cat():
    return load(CATALOG)


def raw():
    return yaml.safe_load((CATALOG / "policy.yaml").read_text())


def services():
    return yaml.safe_load((CATALOG / "services.yaml").read_text())


def test_repository_policy_is_valid(cat):
    assert "postgres" in cat.policy.never_touch
    assert cat.pool_budget == 80
    assert cat.flag_owner["gift_cards_enabled"] == "payments"


def test_unknown_keys_are_rejected():
    data = raw()
    data["services"]["orders"]["extra"] = True
    with pytest.raises(ValidationError):
        Policy.model_validate(data)


def test_unknown_action_in_service_is_rejected():
    data = raw()
    data["services"]["orders"]["actions"].append("exec")
    with pytest.raises(ValidationError):
        Policy.model_validate(data)


@pytest.mark.parametrize(
    "mutate, error",
    [
        (lambda d: d["services"].update({"ghost": {"actions": ["restart"]}}), "ghost"),
        (lambda d: d["services"].update({"postgres": {"actions": ["restart"]}}), "both"),
        (lambda d: d["never_touch"].remove("postgres"), "postgres must be"),
        (lambda d: d["services"].update({"redis": {"actions": ["rollback"]}}), "deployer"),
        (lambda d: d["config_keys"]["LOG_LEVEL"]["services"].append("redis"), "set_config"),
        (lambda d: d["rate_limits"].pop("restart"), "missing restart"),
    ],
)
def test_cross_check_errors(mutate, error):
    data = copy.deepcopy(raw())
    mutate(data)
    errors = cross_check(Catalog(Policy.model_validate(data), services()))
    assert any(error in e for e in errors), errors


def test_pool_budget_must_cover_the_baseline():
    sy = services()
    sy["postgres"]["pool_budget"] = 20
    errors = cross_check(Catalog(Policy.model_validate(raw()), sy))
    assert any("exceed pool_budget" in e for e in errors)


def rule(cat, key):
    return cat.policy.config_keys[key]


@pytest.mark.parametrize(
    "key, value, want",
    [
        ("DB_POOL_MAX", 10, "10"),
        ("DB_POOL_MAX", "10", "10"),
        ("HTTP_READ_TIMEOUT", 2, "2"),
        ("HTTP_READ_TIMEOUT", "2.5", "2.5"),
        ("LOG_LEVEL", "INFO", "INFO"),
        ("PROVIDER_URL", "http://mock-provider:8000", "http://mock-provider:8000"),
        ("PROVIDER_URL", "http://mock-provider", "http://mock-provider"),
    ],
)
def test_config_values_accepted(cat, key, value, want):
    assert check_config_value(rule(cat, key), value) == want


@pytest.mark.parametrize(
    "key, value",
    [
        ("DB_POOL_MAX", 0),
        ("DB_POOL_MAX", 21),
        ("DB_POOL_MAX", 2.5),
        ("DB_POOL_MAX", "ten"),
        ("DB_POOL_MAX", True),
        ("HTTP_READ_TIMEOUT", "nan"),
        ("HTTP_READ_TIMEOUT", 0.1),
        ("LOG_LEVEL", "TRACE"),
        ("PROVIDER_URL", "http://mock-provder:8000"),
        ("PROVIDER_URL", "https://mock-provider:8000"),
        ("PROVIDER_URL", "http://mock-provider:9001"),
        ("PROVIDER_URL", "http://user:pw@mock-provider:8000"),
        ("PROVIDER_URL", "http://mock-provider:8000/x?y=1"),
        ("PROVIDER_URL", "http://evil.example@mock-provider"),
        ("PROVIDER_URL", "http://mock-provider:8000 "),
    ],
)
def test_config_values_refused(cat, key, value):
    with pytest.raises(ValueError):
        check_config_value(rule(cat, key), value)


def body(model, **kw):
    return model.model_validate({"incident_id": "inc-1", **kw})


@pytest.mark.parametrize(
    "action, model, kw, reason",
    [
        ("restart", m.Restart, {"service": "postgres"}, "never changed"),
        ("restart", m.Restart, {"service": "mock-provider"}, "never changed"),
        ("restart", m.Restart, {"service": "deployer"}, "unknown service"),
        ("scale", m.Scale, {"service": "gateway", "replicas": 2}, "not allowed"),
        ("rollback", m.Rollback, {"service": "redis", "tag": "1.0.0"}, "not allowed"),
        ("scale", m.Scale, {"service": "orders", "replicas": 5}, "replicas"),
        (
            "set_config",
            m.SetConfig,
            {"service": "orders", "key": "DATABASE_URL", "value": "x"},
            "may not be changed",
        ),
        (
            "set_config",
            m.SetConfig,
            {"service": "orders", "key": "PROVIDER_URL", "value": "http://mock-provider:8000"},
            "on orders",
        ),
    ],
)
def test_policy_refusals(cat, action, model, kw, reason):
    with pytest.raises(Refuse) as exc:
        policy_check(action, body(model, **kw), cat)
    assert exc.value.status == 422 and reason in exc.value.reason


def test_policy_allows(cat):
    policy_check("restart", body(m.Restart, service="redis"), cat)
    policy_check("scale", body(m.Scale, service="orders", replicas=1), cat)
    policy_check(
        "set_config",
        body(
            m.SetConfig, service="payments", key="PROVIDER_URL", value="http://mock-provider:8000"
        ),
        cat,
    )


def test_models_forbid_extra_fields():
    with pytest.raises(ValidationError):
        body(m.Restart, service="orders", force=True)


def test_models_are_strict():
    with pytest.raises(ValidationError):
        body(m.Scale, service="orders", replicas="2")
    with pytest.raises(ValidationError):
        body(m.ToggleFlag, flag="x", enabled="true")
