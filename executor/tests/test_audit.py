import sqlite3

import pytest

from executor.audit import GENESIS, AuditLog, Replay


@pytest.fixture
def log(tmp_path):
    a = AuditLog(tmp_path / "audit.db")
    yield a
    a.close()


def add(log, decision="refused", **kw):
    return log.append(
        action="restart", decision=decision, params={"service": "orders"}, incident_id="inc-1", **kw
    )


def test_chain_links_rows(log):
    r1, r2, r3 = add(log), add(log), add(log, reason="x")
    assert r1["prev_hash"] == GENESIS
    assert r2["prev_hash"] == r1["hash"] and r3["prev_hash"] == r2["hash"]
    assert log.verify() == {"valid": True, "rows": 3, "head_hash": r3["hash"]}


def test_update_and_delete_are_blocked(log):
    add(log)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        log.db.execute("update audit set reason = 'edited'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        log.db.execute("delete from audit")
    assert log.verify()["valid"]


def test_tampering_is_detected(log):
    add(log)
    add(log)
    add(log)
    log.db.execute("drop trigger audit_no_update")
    log.db.execute("update audit set reason = 'edited' where id = 2")
    out = log.verify()
    assert out["valid"] is False and out["first_bad_id"] == 2


def test_deleted_middle_row_is_detected(log):
    for _ in range(3):
        add(log)
    log.db.execute("drop trigger audit_no_delete")
    log.db.execute("delete from audit where id = 2")
    out = log.verify()
    assert out["valid"] is False and out["first_bad_id"] == 3


def test_jti_can_be_approved_once(log):
    add(log, decision="approved", jti="j-1")
    with pytest.raises(Replay):
        add(log, decision="approved", jti="j-1")
    # refused/executed rows may repeat the jti (they record what happened to it)
    add(log, decision="executed", jti="j-1")
    add(log, decision="refused", jti="j-1")
    assert log.verify() == {"valid": True, "rows": 3, "head_hash": log.list()[0]["hash"]}


def test_emit_gets_every_committed_row(tmp_path):
    seen = []
    a = AuditLog(tmp_path / "a.db", emit=seen.append)
    a.append(action="restart", decision="approved", params={}, jti="j")
    with pytest.raises(Replay):
        a.append(action="restart", decision="approved", params={}, jti="j")
    assert [r["id"] for r in seen] == [1]


def test_list_filters_by_incident(log):
    add(log)
    log.append(action="restart", decision="refused", params={}, incident_id="inc-2")
    assert [r["incident_id"] for r in log.list("inc-2")] == ["inc-2"]
