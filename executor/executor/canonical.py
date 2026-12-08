"""Canonical JSON and the params hash an approval token is bound to.

The approver (scripts/approve.py, on the host) and the executor compute the same value:

    sha256(canonical({"action": ..., "params": ..., "incident_id": ...}))

where canonical() is json.dumps(sort_keys=True, separators=(",", ":")). `params` is the request
body without `incident_id`, exactly as sent (parsed JSON, so key order and whitespace do not
matter; 1 and 1.0 or "1" and 1 do). Keep this file standard-library only: approve.py imports it.
"""

import hashlib
import json
from typing import Any


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def split_body(body: dict) -> tuple[Any, dict]:
    """(incident_id, params): params is the body without incident_id."""
    return body.get("incident_id"), {k: v for k, v in body.items() if k != "incident_id"}


def params_hash(action: str, params: dict, incident_id: Any) -> str:
    return sha256_hex(canonical({"action": action, "params": params, "incident_id": incident_id}))
