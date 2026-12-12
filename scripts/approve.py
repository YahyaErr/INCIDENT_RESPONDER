#!/usr/bin/env python3
"""Approve one executor action and print a signed, single-use token. Runs on the host only.

    make approve action=rollback incident=inc-0001 params='{"service":"payments","tag":"1.0.0"}'
                 [approver=alice]

1. Asks the executor for a dry run (127.0.0.1:EXECUTOR_PORT) and shows what it found. A refused
   dry run ends here: the real call would be refused too.
2. Checks that the executor's params_hash equals the one computed here (same canonical JSON,
   executor/canonical.py).
3. Shows a summary and asks "Approve? [y/N]" on the terminal.
4. Prints the token (only the token goes to stdout: T=$(make -s approve ...)). Claims: jti
   (uuid4), action, params_hash, incident_id, approver ($USER or --approver), iat, exp (+5 min).
5. Appends jti, action, params_hash, incident and times (never the token) to
   secrets/approver/issued.jsonl.

The private key (secrets/approver/approver.key, make keys) is read here and nowhere else.
Run with the executor's environment (pyjwt): uv run --package executor python scripts/approve.py
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization

from executor.canonical import params_hash

ROOT = Path(__file__).resolve().parents[1]
KEY = ROOT / "secrets" / "approver" / "approver.key"
ISSUED = ROOT / "secrets" / "approver" / "issued.jsonl"
ACTIONS = ("restart", "rollback", "scale", "set_config", "toggle_flag", "pg_terminate")
INCIDENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
APPROVER = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
LIFETIME = 300


class Abort(Exception):
    pass


def parse_params(text: str) -> dict:
    try:
        params = json.loads(text or "{}")
    except ValueError as exc:
        raise Abort(f"params is not valid JSON: {exc}") from exc
    if not isinstance(params, dict):
        raise Abort("params must be a JSON object")
    if "incident_id" in params:
        raise Abort("give the incident with incident=..., not inside params")
    return params


def build_claims(action: str, incident: str, params: dict, approver: str, now: int) -> dict:
    return {
        "jti": str(uuid.uuid4()),
        "action": action,
        "params_hash": params_hash(action, params, incident),
        "incident_id": incident,
        "approver": approver,
        "iat": now,
        "exp": now + LIFETIME,
    }


def sign(claims: dict, key_pem: bytes) -> str:
    key = serialization.load_pem_private_key(key_pem, None)
    return jwt.encode(claims, key, algorithm="EdDSA")


def executor_url() -> str:
    port = "8092"
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("EXECUTOR_PORT="):
                port = line.split("=", 1)[1].strip() or port
    return os.environ.get("EXECUTOR_URL", f"http://127.0.0.1:{port}")


def dry_run(base: str, action: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"{base}/actions/{action}?dry_run=true",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-Responder-Id": "approver"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {"reason": e.reason}
    except OSError as exc:
        raise Abort(f"executor not reachable at {base}: {exc}") from exc


def ask(question: str, tty: str = "/dev/tty") -> bool:
    # Separate read and write handles: a terminal is not seekable, so mode "r+" always fails.
    try:
        with open(tty, "w") as out, open(tty) as inp:
            out.write(question)
            out.flush()
            answer = inp.readline().strip().lower()
    except OSError as exc:
        raise Abort(f"approval needs a terminal ({exc})") from exc
    return answer in ("y", "yes")


def err(text: str = "") -> None:
    print(text, file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Approve one executor action")
    ap.add_argument("--action", default=os.environ.get("APPROVE_ACTION", ""))
    ap.add_argument("--incident", default=os.environ.get("APPROVE_INCIDENT", ""))
    ap.add_argument("--params", default=os.environ.get("APPROVE_PARAMS", "{}"))
    ap.add_argument(
        "--approver", default=os.environ.get("APPROVE_APPROVER") or os.environ.get("USER", "")
    )
    args = ap.parse_args(argv)
    try:
        if args.action not in ACTIONS:
            raise Abort(f"action must be one of {', '.join(ACTIONS)}")
        if not INCIDENT.match(args.incident):
            raise Abort("incident must match [A-Za-z0-9][A-Za-z0-9_.-]{0,63}, e.g. inc-0001")
        if not APPROVER.match(args.approver):
            raise Abort("approver must be 1-64 of [A-Za-z0-9_.@-] (set approver=...)")
        if not KEY.exists():
            raise Abort("no approver key: run make keys")
        params = parse_params(args.params)
        body = {"incident_id": args.incident, **params}
        local_hash = params_hash(args.action, params, args.incident)

        base = executor_url()
        status, reply = dry_run(base, args.action, body)
        err(f"dry run ({base}): HTTP {status} {reply.get('decision', '')}")
        if status != 200:
            err(f"  refused: {reply.get('reason')}")
            if reply.get("detail") is not None:
                err("  detail: " + json.dumps(reply["detail"], indent=2).replace("\n", "\n  "))
            err("not signed: the real call would be refused as well.")
            return 1
        if reply.get("params_hash") != local_hash:
            raise Abort(
                f"params_hash mismatch: executor {reply.get('params_hash')} vs local {local_hash}"
            )

        err("")
        err(f"  action:      {args.action}")
        err(f"  incident:    {args.incident}")
        err("  params:      " + json.dumps(params, indent=2).replace("\n", "\n               "))
        err(f"  approver:    {args.approver}")
        err("  valid:       5 minutes from your approval, single use")
        err(f"  params_hash: {local_hash}")
        err("  live checks: " + json.dumps(reply.get("checks"), indent=2).replace("\n", "\n  "))
        err(f"  rate:        {json.dumps(reply.get('rate'))}")
        err("")
        if not ask("Approve? [y/N] "):
            err("not approved; no token issued.")
            return 1

        now = int(time.time())  # the 5 minutes start at approval, not at the summary
        expires = datetime.fromtimestamp(now + LIFETIME, UTC).isoformat(timespec="seconds")
        claims = build_claims(args.action, args.incident, params, args.approver, now)
        token = sign(claims, KEY.read_bytes())
        record = {k: claims[k] for k in ("jti", "action", "params_hash", "incident_id", "approver")}
        record |= {
            "issued_at": datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds"),
            "expires_at": expires,
        }
        fd = os.open(ISSUED, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(record) + "\n")
        err(f"approved: jti {claims['jti']}, valid until {expires}")
        print(token)
        return 0
    except Abort as exc:
        err(f"ERROR: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
