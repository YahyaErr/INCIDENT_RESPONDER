"""pg_terminate: protected sessions, filter selection, session identity."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from executor import models as m
from executor.actions import Refuse, policy_check, protection, same_start, select_sessions
from executor.policy import load

from .conftest import CATALOG

NOW = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def cat():
    return load(CATALOG)


@pytest.fixture(scope="module")
def pol(cat):
    return cat.policy.pg_terminate


def session(pid, app="orders", role="app_rw", state="idle in transaction", age=120, **kw):
    row = {
        "pid": pid,
        "usename": role,
        "application_name": app,
        "state": state,
        "backend_type": "client backend",
        "backend_start": NOW - timedelta(seconds=age + 10),
        "state_change": NOW - timedelta(seconds=age),
        "rolsuper": False,
        "state_age_seconds": float(age),
    }
    row.update(kw)
    return row


@pytest.mark.parametrize(
    "row, reason",
    [
        (session(1, role="app", rolsuper=True), "superuser"),
        (session(1, role="postgres"), "protected role"),
        (session(1, role="monitoring"), "protected role"),
        (session(1, role="responder_read"), "protected role"),
        (session(1, role="responder_signal"), "protected role"),
        (session(1, role="flag_writer"), "protected role"),
        (session(1, app="executor"), "protected application"),
        (session(1, app="inspector"), "protected application"),
        (session(1, app="responder-shell"), "protected application"),
        (session(1, backend_type="autovacuum worker"), "not a client backend"),
        (session(1, role=None), "no role"),
        (session(1, role="someone_else"), "not allowed"),
    ],
)
def test_protected_sessions(pol, row, reason):
    assert reason in (protection(row, pol) or "")


def test_app_session_is_not_protected(pol):
    assert protection(session(1), pol) is None


def filt(**kw):
    base = {
        "application_name": "orders",
        "state": "idle in transaction",
        "min_age_seconds": 60,
        "max_count": 2,
    }
    return m.TerminateFilter.model_validate(base | kw)


def test_filter_matches_state_age_and_caps_oldest_first(pol):
    rows = [
        session(10, age=100),
        session(11, age=300),
        session(12, age=200),
        session(13, age=30),  # too young
        session(14, state="active", age=500),  # other state
        session(15, app="payments", age=500),  # other application
        session(16, role="monitoring", age=900),  # protected
    ]
    out = select_sessions(rows, filt(), pol)
    assert [r["pid"] for r in out["targets"]] == [11, 12]
    assert [r["pid"] for r in out["over_cap"]] == [10]
    assert out["protected"] == [{"pid": 16, "reason": "protected role monitoring"}]


def test_filter_cap_never_exceeds_policy(pol):
    rows = [session(i, age=100 + i) for i in range(30)]
    f = m.TerminateFilter.model_construct(
        application_name="orders", state="idle in transaction", min_age_seconds=60, max_count=50
    )
    assert len(select_sessions(rows, f, pol)["targets"]) == pol.max_count


def body(**kw):
    return m.PgTerminate.model_validate({"incident_id": "inc-1", **kw})


@pytest.mark.parametrize(
    "f, reason",
    [
        ({"state": "active"}, "state must be"),
        ({"min_age_seconds": 5}, "min_age_seconds"),
        ({"max_count": 21}, "max_count"),
        ({"application_name": "inspector"}, "protected"),
        ({"application_name": "responder"}, "protected"),
    ],
)
def test_filter_policy(cat, f, reason):
    base = {
        "application_name": "orders",
        "state": "idle in transaction",
        "min_age_seconds": 60,
        "max_count": 5,
    }
    with pytest.raises(Refuse) as exc:
        policy_check("pg_terminate", body(filter=base | f), cat)
    assert exc.value.status == 422 and reason in exc.value.reason


def test_pid_mode_for_protected_app_is_refused(cat):
    b = body(
        pid=5,
        expected_application_name="executor",
        expected_backend_start="2026-12-08T11:00:00+00:00",
    )
    with pytest.raises(Refuse):
        policy_check("pg_terminate", b, cat)


def test_modes_are_exclusive():
    f = {"application_name": "orders", "state": "idle", "min_age_seconds": 60, "max_count": 1}
    with pytest.raises(ValidationError):
        body(pid=5, filter=f)
    with pytest.raises(ValidationError):
        body(pid=5)
    with pytest.raises(ValidationError):
        body(pid=5, expected_application_name="orders", expected_backend_start="yesterday")
    with pytest.raises(ValidationError):
        body(
            pid=5, expected_application_name="orders", expected_backend_start="2026-12-08T11:00:00"
        )  # no timezone


def test_same_start():
    actual = datetime(2026, 12, 8, 11, 0, 0, 123456, tzinfo=UTC)
    assert same_start("2026-12-08T11:00:00+00:00", actual)  # inspector precision
    assert same_start("2026-12-08T12:00:00+01:00", actual)
    assert same_start("2026-12-08T11:00:00.123456+00:00", actual)
    assert not same_start("2026-12-08T11:00:00.123457+00:00", actual)
    assert not same_start("2026-12-08T11:00:01+00:00", actual)
