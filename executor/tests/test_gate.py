"""The gate through the HTTP API, with faked actions."""

import time

from executor.actions import Refuse

BODY = {"incident_id": "inc-1", "service": "orders"}
HDR = {"X-Responder-Id": "responder-1"}


def post(client, action, body, token=None, dry_run=False, headers=HDR):
    h = dict(headers)
    if token:
        h["Authorization"] = f"Bearer {token}"
    url = f"/actions/{action}" + ("?dry_run=true" if dry_run else "")
    return client.post(url, json=body, headers=h)


def decisions(client):
    return [r["decision"] for r in reversed(client.state.audit.list())]


def test_executes_with_a_valid_token(client, token):
    r = post(client, "restart", BODY, token("restart", BODY))
    assert r.status_code == 200, r.text
    assert r.json()["decision"] == "executed"
    assert client.fake.runs == [("restart", BODY)]
    assert decisions(client) == ["approved", "executed"]


def test_no_token_401(client):
    r = post(client, "restart", BODY)
    assert r.status_code == 401
    assert client.fake.runs == [] and decisions(client) == ["refused"]


def test_missing_responder_id_401(client, token):
    r = post(client, "restart", BODY, token("restart", BODY), headers={})
    assert r.status_code == 401


def test_expired_401(client, token):
    now = int(time.time())
    r = post(client, "restart", BODY, token("restart", BODY, iat=now - 400, exp=now - 100))
    assert r.status_code == 401 and "expired" in r.json()["reason"]


def test_wrong_params_403(client, token):
    t = token("restart", BODY)
    r = post(client, "restart", {**BODY, "service": "payments"}, t)
    assert r.status_code == 403
    assert client.fake.runs == []


def test_token_for_another_action_403(client, token):
    r = post(client, "restart", BODY, token("rollback", BODY))
    assert r.status_code == 403


def test_replay_409(client, token):
    t = token("restart", BODY)
    assert post(client, "restart", BODY, t).status_code == 200
    r = post(client, "restart", BODY, t)
    assert r.status_code == 409 and "replay" in r.json()["reason"]
    assert len(client.fake.runs) == 1


def test_step_2_comes_before_step_4(client, token):
    # A signed token for an unknown service, sent with different params: 403, not 422.
    bad = {"incident_id": "inc-1", "service": "nope"}
    r = post(client, "restart", {**bad, "service": "nope2"}, token("restart", bad))
    assert r.status_code == 403


def test_jti_is_used_up_even_when_policy_refuses(client, token):
    bad = {"incident_id": "inc-1", "service": "postgres"}
    t = token("restart", bad)
    assert post(client, "restart", bad, t).status_code == 422
    assert post(client, "restart", bad, t).status_code == 409
    assert decisions(client) == ["approved", "refused", "refused"]


def test_unknown_service_422(client, token):
    bad = {"incident_id": "inc-1", "service": "deployer"}
    r = post(client, "restart", bad, token("restart", bad))
    assert r.status_code == 422


def test_unknown_config_key_422(client, token):
    bad = {"incident_id": "inc-1", "service": "orders", "key": "DATABASE_URL", "value": "x"}
    r = post(client, "set_config", bad, token("set_config", bad))
    assert r.status_code == 422


def test_extra_field_422(client, token):
    bad = {**BODY, "force": True}
    r = post(client, "restart", bad, token("restart", bad))
    assert r.status_code == 422


def test_third_restart_429(client, token):
    for _ in range(2):
        assert post(client, "restart", BODY, token("restart", BODY)).status_code == 200
    r = post(client, "restart", BODY, token("restart", BODY))
    assert r.status_code == 429
    # another service is not limited by orders' restarts
    other = {"incident_id": "inc-1", "service": "payments"}
    assert post(client, "restart", other, token("restart", other)).status_code == 200


def test_locked_target_423(client, token):
    client.state.locks.held.add("orders")
    r = post(client, "restart", BODY, token("restart", BODY))
    assert r.status_code == 423
    # pg_terminate on orders sessions shares the orders lock
    body = {
        "incident_id": "inc-1",
        "filter": {
            "application_name": "orders",
            "state": "idle in transaction",
            "min_age_seconds": 60,
            "max_count": 5,
        },
    }
    r = post(client, "pg_terminate", body, token("pg_terminate", body))
    assert r.status_code == 423
    client.state.locks.held.discard("orders")
    assert post(client, "restart", BODY, token("restart", BODY)).status_code == 200


def test_lock_is_released_after_a_refusal(client, token):
    client.fake.refuse = Refuse(409, "requires escalation")
    r = post(client, "restart", BODY, token("restart", BODY))
    assert r.status_code == 409 and "escalation" in r.json()["reason"]
    assert client.state.locks.held == set()


def test_failed_action_502(client, token):
    client.fake.ok = False
    r = post(client, "restart", BODY, token("restart", BODY))
    assert r.status_code == 502 and r.json()["decision"] == "failed"


def test_dry_run_needs_no_token_and_changes_nothing(client):
    r = post(client, "restart", BODY, dry_run=True, headers={})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["decision"] == "dry_run" and j["checks"] == {"fake": True}
    assert len(j["params_hash"]) == 64
    assert client.fake.runs == []


def test_dry_run_runs_policy_checks(client):
    bad = {"incident_id": "inc-1", "service": "postgres"}
    r = post(client, "restart", bad, dry_run=True)
    assert r.status_code == 422 and r.json()["reason"].startswith("dry run:")


def test_dry_runs_do_not_count_for_rate_limits(client, token):
    for _ in range(5):
        post(client, "restart", BODY, dry_run=True)
    assert post(client, "restart", BODY, token("restart", BODY)).status_code == 200


def test_unknown_action_and_large_body(client):
    assert client.post("/actions/exec", json={}).status_code == 404
    big = {"incident_id": "inc-1", "service": "x" * 5000}
    assert post(client, "restart", big, dry_run=True).status_code == 413


def test_every_attempt_is_audited_and_chain_is_valid(client, token):
    post(client, "restart", BODY)
    post(client, "restart", BODY, token("restart", BODY))
    post(client, "restart", BODY, dry_run=True)
    assert decisions(client) == ["refused", "approved", "executed", "dry_run"]
    v = client.get("/audit/verify").json()
    assert v["valid"] and v["rows"] == 4
    rows = client.get("/audit", params={"incident_id": "inc-1"}).json()["rows"]
    assert len(rows) == 4
