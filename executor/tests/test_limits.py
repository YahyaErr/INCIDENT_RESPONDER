"""Rate limits (sliding window over the audit log) and the per-target lock."""

import pytest

from executor import models as m
from executor.actions import Refuse, lock_key
from executor.audit import AuditLog
from executor.main import KeyLocks, rate_check
from executor.policy import load

from .conftest import CATALOG

T0 = 1_800_000_000.0


@pytest.fixture
def cat():
    return load(CATALOG)


@pytest.fixture
def clock():
    return {"now": T0}


@pytest.fixture
def log(tmp_path, clock):
    a = AuditLog(tmp_path / "a.db", clock=lambda: clock["now"])
    yield a
    a.close()


def restart(log, service="orders", decision="executed"):
    log.append(
        action="restart", decision=decision, params={"service": service}, incident_id="inc-1"
    )


def test_window_slides(cat, log, clock):
    restart(log)
    clock["now"] += 1000
    restart(log)
    with pytest.raises(Refuse) as exc:
        rate_check("restart", {"service": "orders"}, cat, log, clock["now"])
    assert exc.value.status == 429
    # the first restart leaves the 1800 s window
    assert rate_check("restart", {"service": "orders"}, cat, log, T0 + 1801)["recent"] == 1


def test_failed_counts_refused_and_dry_run_do_not(cat, log):
    restart(log, decision="failed")
    restart(log, decision="refused")
    restart(log, decision="dry_run")
    restart(log, decision="approved")
    assert rate_check("restart", {"service": "orders"}, cat, log, T0)["recent"] == 1


def test_limit_is_per_service(cat, log):
    restart(log)
    restart(log)
    assert rate_check("restart", {"service": "payments"}, cat, log, T0)["recent"] == 0


def test_pg_terminate_limit_is_per_action(cat, log):
    for app in ("orders", "inventory", "payments", "notifier", "orders"):
        log.append(
            action="pg_terminate", decision="executed", params={"filter": {"application_name": app}}
        )
    with pytest.raises(Refuse):
        rate_check("pg_terminate", {"filter": {"application_name": "x"}}, cat, log, T0)


def test_global_limit(cat, log):
    for i in range(10):
        log.append(
            action="set_config",
            decision="executed",
            params={"service": f"s{i}", "key": "LOG_LEVEL", "value": "INFO"},
        )
    with pytest.raises(Refuse, match="actions in the last"):
        rate_check("restart", {"service": "orders"}, cat, log, T0)


def test_key_locks():
    locks = KeyLocks()
    assert locks.try_acquire("orders")
    assert not locks.try_acquire("orders")
    assert locks.try_acquire("payments")
    locks.release("orders")
    assert locks.try_acquire("orders")


def test_lock_keys(cat):
    def b(model, **kw):
        return model.model_validate({"incident_id": "i", **kw})

    assert lock_key("restart", b(m.Restart, service="orders"), cat) == "orders"
    assert (
        lock_key("toggle_flag", b(m.ToggleFlag, flag="gift_cards_enabled", enabled=True), cat)
        == "payments"
    )
    f = {"application_name": "orders", "state": "idle", "min_age_seconds": 30, "max_count": 1}
    assert lock_key("pg_terminate", b(m.PgTerminate, filter=f), cat) == "orders"
