import hashlib

from executor.canonical import canonical, params_hash, split_body


def test_canonical_is_sorted_and_compact():
    assert canonical({"b": 1, "a": {"y": [1, 2], "x": "s"}}) == '{"a":{"x":"s","y":[1,2]},"b":1}'


def test_key_order_and_whitespace_do_not_matter():
    a = params_hash("rollback", {"service": "payments", "tag": "1.0.0"}, "inc-1")
    b = params_hash("rollback", {"tag": "1.0.0", "service": "payments"}, "inc-1")
    assert a == b


def test_hash_matches_the_spec_formula():
    want = hashlib.sha256(
        b'{"action":"restart","incident_id":"inc-1","params":{"service":"orders"}}'
    ).hexdigest()
    assert params_hash("restart", {"service": "orders"}, "inc-1") == want


def test_every_part_changes_the_hash():
    base = params_hash("scale", {"service": "orders", "replicas": 1}, "inc-1")
    assert params_hash("restart", {"service": "orders", "replicas": 1}, "inc-1") != base
    assert params_hash("scale", {"service": "orders", "replicas": 2}, "inc-1") != base
    assert params_hash("scale", {"service": "orders", "replicas": 1}, "inc-2") != base
    # types matter: "1" is not 1
    assert params_hash("scale", {"service": "orders", "replicas": "1"}, "inc-1") != base


def test_split_body_removes_only_incident_id():
    assert split_body({"incident_id": "i", "service": "s"}) == ("i", {"service": "s"})
