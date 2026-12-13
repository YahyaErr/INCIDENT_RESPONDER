"""scripts/review.py (host side): tokens it signs pass the executor's checks; nothing is signed
without the terminal answer or when a dry run refuses."""

import importlib.util
import json
from pathlib import Path

import pytest

from executor.canonical import params_hash
from executor.tokens import PublicKey, verify

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


keys = load("keys")
review = load("review")
ACTIONS = [
    {"action": "rollback", "params": {"service": "payments", "tag": "1.0.0"}, "why": "release"},
    {"action": "restart", "params": {"service": "notifier"}, "why": "stuck"},
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "approver"
    keys.generate(base)
    priv, pub = keys.paths(base)
    ap = review.approve
    monkeypatch.setattr(ap, "KEY", priv)
    monkeypatch.setattr(ap, "ISSUED", base / "issued.jsonl")
    posted, answers, refusals = [], [], set()

    def call(method, path, body=None):
        if method == "GET":
            proposal = {"id": "inc-9-p1", "incident_id": "inc-9", "status": "pending",
                        "actions": ACTIONS, "created_at": "2026-12-13T10:00:00"}  # fmt: skip
            return 200, {"proposal": proposal, "context": {"plan": {"outcome": "resolve"}}}
        posted.append((path, body))
        return 202, {"status": "accepted"}

    def dry_run(base_url, action, body):
        if action in refusals:
            return 409, {"decision": "refused", "reason": "precondition"}
        params = {k: v for k, v in body.items() if k != "incident_id"}
        return 200, {"decision": "dry_run", "params_hash": params_hash(action, params, "inc-9")}

    monkeypatch.setattr(review, "call", call)
    monkeypatch.setattr(ap, "dry_run", dry_run)
    monkeypatch.setattr(ap, "ask", lambda q: answers.pop(0) == "y")
    monkeypatch.setattr(review, "read_line", lambda q: answers.pop(0))
    return {"posted": posted, "answers": answers, "refusals": refusals, "pub": pub, "base": base}


def test_yes_signs_one_token_per_action_that_the_executor_accepts(env):
    env["answers"].append("y")
    assert review.review("inc-9-p1", "alice") == 0
    [(path, body)] = env["posted"]
    assert path == "/proposals/inc-9-p1/decision"
    assert body["decision"] == "approve" and body["approver"] == "alice"
    assert len(body["tokens"]) == 2
    key = PublicKey(str(env["pub"])).get()
    for token, a in zip(body["tokens"], ACTIONS, strict=True):
        claims = verify(token, key)
        assert claims.params_hash == params_hash(a["action"], a["params"], "inc-9")
        assert claims.incident_id == "inc-9" and claims.approver == "alice"
    issued = [json.loads(x) for x in (env["base"] / "issued.jsonl").read_text().splitlines()]
    assert [i["proposal_id"] for i in issued] == ["inc-9-p1", "inc-9-p1"]
    assert all("token" not in i for i in issued)


def test_no_with_a_reason_rejects_and_signs_nothing(env):
    env["answers"] += ["n", "wrong service"]
    assert review.review("inc-9-p1", "alice") == 0
    [(_, body)] = env["posted"]
    assert body == {"decision": "reject", "approver": "alice", "reason": "wrong service"}
    assert not (env["base"] / "issued.jsonl").exists()


def test_no_without_a_reason_leaves_it_pending(env):
    env["answers"] += ["", ""]
    assert review.review("inc-9-p1", "alice") == 1
    assert env["posted"] == []


def test_a_refused_dry_run_signs_nothing_and_asks_nothing(env):
    env["refusals"].add("restart")
    assert review.review("inc-9-p1", "alice") == 1
    assert env["posted"] == [] and env["answers"] == []
    assert not (env["base"] / "issued.jsonl").exists()


def test_reject_needs_a_reason(env):
    with pytest.raises(review.approve.Abort):
        review.reject("inc-9-p1", "  ", "alice")
