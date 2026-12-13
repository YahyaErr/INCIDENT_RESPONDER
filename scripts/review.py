#!/usr/bin/env python3
"""Review the agent's proposals on the host (the only place the approver's private key exists).

    make pending                         proposals waiting for a decision
    make review id=<proposal>            show it, dry-run every action, ask y/N on the terminal,
                                         sign one token per action, post the decision
    make reject id=<proposal> reason=..  post a rejection

The proposal API is approval-gateway on 127.0.0.1:${APPROVAL_PORT:-8095}; dry runs go to the
executor on 127.0.0.1:${EXECUTOR_PORT:-8092}. A human answers the question: never a script.
Tokens are signed exactly like `make approve` (5 minutes, single use, logged in
secrets/approver/issued.jsonl) and only after the answer.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import approve  # noqa: E402  (same folder: signing, dry run, the terminal question)

ROOT = Path(__file__).resolve().parents[1]


def env_port(name: str, default: str) -> str:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip() or default
    return default


API = os.environ.get("APPROVAL_URL", f"http://127.0.0.1:{env_port('APPROVAL_PORT', '8095')}")


def call(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        f"{API}{path}", data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {"detail": e.reason}
    except OSError as exc:
        raise approve.Abort(f"approval API not reachable at {API}: {exc}") from exc


def read_line(question: str, tty: str = "/dev/tty") -> str:
    try:
        with open(tty, "w") as out, open(tty) as inp:
            out.write(question)
            out.flush()
            return inp.readline().strip()
    except OSError as exc:
        raise approve.Abort(f"needs a terminal ({exc})") from exc


def out(text: str = "") -> None:
    print(text, file=sys.stderr)


def short(value: object, width: int = 110) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 3] + "..."


def pending() -> int:
    status, body = call("GET", "/proposals?status=pending")
    if status != 200:
        raise approve.Abort(f"HTTP {status}: {body}")
    if not body:
        out("(no pending proposals)")
        return 0
    for p in body:
        actions = ", ".join(f"{a['action']} {short(a.get('params'), 60)}" for a in p["actions"])
        out(f"{p['id']}  created {str(p['created_at'])[:19]}  {actions}")
    out("\nmake review id=<proposal>   |   make reject id=<proposal> reason='...'")
    return 0


def show(p: dict) -> None:
    ctx = p.get("context") or {}
    triage = ctx.get("triage") or {}
    plan = ctx.get("plan") or {}
    out(f"proposal {p['id']}   incident {p['incident_id']}   status {p['status']}")
    if triage.get("summary"):
        out(f"\nsummary:   {triage['summary']}")
    hypotheses = ctx.get("hypotheses") or []
    for i, h in enumerate(hypotheses):
        tag = "root cause" if i == 0 else "also     "
        out(f"{tag}: [{h.get('confidence', 0):.2f}] {h.get('service')} / {h.get('category')}: "
            f"{short(h.get('mechanism'), 200)}")  # fmt: skip
        out(f"           trigger: {short(h.get('trigger'), 150)}; evidence "
            f"{', '.join(h.get('supporting_evidence') or [])}")  # fmt: skip
    out(f"\nplan:      {plan.get('outcome')}: {short(plan.get('rationale'), 300)}")
    out(f"effect:    {short(plan.get('expected_effect'), 200)}")
    out(f"risks:     {short(plan.get('risks'), 200)}")
    evidence = ctx.get("evidence") or {}
    cited = plan.get("evidence_ids") or []
    if cited:
        out("\nevidence the plan cites:")
        for eid in cited:
            item = evidence.get(eid) or {}
            first = str(item.get("summary") or "").splitlines()[:1]
            out(f"  {eid} {item.get('tool')}: {short(first[0] if first else '', 100)}")
            out(f"     query: {short(item.get('query'), 100)}")


def review(proposal_id: str, approver: str) -> int:
    if not approve.APPROVER.match(approver):
        raise approve.Abort("approver must be 1-64 of [A-Za-z0-9_.@-] (set approver=...)")
    if not approve.KEY.exists():
        raise approve.Abort("no approver key: run make keys")
    status, body = call("GET", f"/proposals/{proposal_id}")
    if status != 200 or not isinstance(body, dict):
        raise approve.Abort(f"HTTP {status}: {body}")
    p = {**body["proposal"], "context": body.get("context") or {}}
    if p["status"] != "pending":
        raise approve.Abort(f"proposal is {p['status']}, not pending")
    show(p)
    incident = p["incident_id"]
    actions = p["actions"]
    base = approve.executor_url()
    out(f"\nactions ({len(actions)}, run in this order; dry runs against {base}):")
    refused = False
    for i, a in enumerate(actions, 1):
        params = a.get("params") or {}
        code, reply = approve.dry_run(base, a["action"], {"incident_id": incident, **params})
        local = approve.params_hash(a["action"], params, incident)
        ok = code == 200 and reply.get("params_hash") == local
        refused |= not ok
        out(f"  {i}. {a['action']} {json.dumps(params, sort_keys=True)}")
        if a.get("why"):
            out(f"     why: {short(a['why'], 150)}")
        verdict = f"HTTP {code} {reply.get('decision', '')}: {short(reply.get('reason'), 120)}"
        out(f"     dry run: {verdict}")
        if reply.get("checks") is not None:
            out(f"     live checks: {short(reply['checks'], 150)}")
    if refused:
        out("\nthe executor would refuse at least one action: nothing signed.")
        out(f"reject it: make reject id={proposal_id} reason='...'")
        return 1
    out("")
    if not approve.ask(f"Approve all {len(actions)} action(s) for {incident}? [y/N] "):
        reason = read_line("Reason to reject (empty = leave it pending): ")
        if not reason:
            out("left pending; nothing signed.")
            return 1
        return reject(proposal_id, reason, approver)

    now = int(time.time())  # the 5 minutes start at approval
    tokens = []
    for a in actions:
        claims = approve.build_claims(a["action"], incident, a.get("params") or {}, approver, now)
        tokens.append(approve.sign(claims, approve.KEY.read_bytes()))
        record = {k: claims[k] for k in ("jti", "action", "params_hash", "incident_id", "approver")}
        record |= {
            "issued_at": datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds"),
            "expires_at": datetime.fromtimestamp(now + approve.LIFETIME, UTC).isoformat(
                timespec="seconds"
            ),
            "proposal_id": proposal_id,
        }
        fd = os.open(approve.ISSUED, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(record) + "\n")
    status, body = call(
        "POST",
        f"/proposals/{proposal_id}/decision",
        {"decision": "approve", "approver": approver, "tokens": tokens},
    )
    if status != 202:
        raise approve.Abort(f"decision not accepted: HTTP {status}: {body}")
    out(f"approved: {len(tokens)} token(s) signed (valid 5 minutes); the agent executes now.")
    out(f"follow it: make incident id={incident}")
    return 0


def reject(proposal_id: str, reason: str, approver: str) -> int:
    if not reason.strip():
        raise approve.Abort("a rejection needs a reason: make reject id=... reason='...'")
    status, body = call(
        "POST",
        f"/proposals/{proposal_id}/decision",
        {"decision": "reject", "approver": approver, "reason": reason.strip()},
    )
    if status != 202:
        raise approve.Abort(f"decision not accepted: HTTP {status}: {body}")
    out(f"rejected {proposal_id}: {reason.strip()}")
    return 0


def main(argv: list[str]) -> int:
    approver = os.environ.get("REVIEW_APPROVER") or os.environ.get("USER", "")
    try:
        if argv[:1] == ["pending"] and len(argv) == 1:
            return pending()
        if argv[:1] == ["review"] and len(argv) == 2 and argv[1]:
            return review(argv[1], approver)
        if argv[:1] == ["reject"] and len(argv) == 3 and argv[1]:
            return reject(argv[1], argv[2], approver)
        out(__doc__ or "")
        return 2
    except approve.Abort as exc:
        out(f"ERROR: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
