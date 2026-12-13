#!/usr/bin/env python3
"""The agent's incidents on the host, through approval-gateway (127.0.0.1:${APPROVAL_PORT:-8095}).

    make incidents                  latest incidents: status, outcome, time to recover
    make incident id=<incident>     one incident's events, one line each
    make postmortem id=<incident>   writes reports/<incident>.md

Standard library only; read-only.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def env_port(name: str, default: str) -> str:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip() or default
    return default


API = os.environ.get("APPROVAL_URL", f"http://127.0.0.1:{env_port('APPROVAL_PORT', '8095')}")


class Abort(Exception):
    pass


def get(path: str, raw: bool = False):
    try:
        with urllib.request.urlopen(f"{API}{path}", timeout=30) as r:
            body = r.read().decode()
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:300]
        raise Abort(f"HTTP {e.code} for {path}: {detail}") from e
    except OSError as exc:
        raise Abort(f"approval API not reachable at {API}: {exc}") from exc
    return body if raw else json.loads(body)


def when(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def minutes(a: datetime | None, b: datetime | None) -> str:
    return f"{(b - a).total_seconds() / 60:.1f} min" if a and b else "-"


def one_line(value: object, width: int = 150) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 3] + "..."


def list_incidents() -> int:
    rows = get("/incidents?limit=30")
    if not rows:
        print("(no incidents)")
        return 0
    print(f"{'incident':<28} {'status':<18} {'mode':<7} {'outcome':<24} {'t0 (UTC)':<20} recover")
    for r in rows:
        t0 = when(r.get("t0"))
        print(
            f"{r['id']:<28} {r['status']:<18} {r['mode']:<7} {r.get('outcome') or '-':<24} "
            f"{t0.strftime('%Y-%m-%d %H:%M:%S') if t0 else '-':<20} "
            f"{minutes(t0, when(r.get('resolved_at')))}"
        )
    return 0


def describe(e: dict) -> str:
    p = e.get("payload") or {}
    kind = e["type"]
    if kind == "llm_call":
        tools = f", tools {p['tool_calls']}" if p.get("tool_calls") else ""
        what = p.get("error") or f"{p.get('total_tokens')} tokens{tools}"
        return (
            f"{p.get('stage')} {p.get('kind')} {p.get('model')} {p.get('prompt')}@v"
            f"{p.get('prompt_version')} try {p.get('attempt')} {p.get('latency_ms')} ms: {what}"
        )
    if kind == "tool_call":
        return f"{p.get('stage')} {p.get('tool')} {one_line(p.get('args'), 100)}"
    if kind == "tool_result":
        first = (str(p.get("summary") or "").splitlines() or [""])[0]
        tag = p.get("evidence_id") or ("ok" if p.get("ok") else "error")
        return f"{p.get('stage')} {p.get('tool')} -> {tag}: {first}"
    if kind == "stage_output":
        return f"{p.get('stage')}: {one_line(p.get('update'))}"
    if kind == "postmortem_written":
        return f"{p.get('outcome')}: {p.get('title') or p.get('narrative_error') or ''}"
    if kind == "verification_check":
        state = "ok" if p.get("ok") else "failing"
        failing = one_line(p.get("failing"), 100)
        return f"check {p.get('n')} {state} held {p.get('held_s')} s: {failing}"
    return one_line(p)


def show_incident(iid: str) -> int:
    body = get(f"/incidents/{iid}")
    inc, events = body["incident"], body["events"]
    t0 = when(inc.get("t0"))
    print(f"{inc['id']}  {inc['status']}  {inc['mode']}  outcome {inc.get('outcome') or '-'}")
    recover = minutes(t0, when(inc.get("resolved_at")))
    print(f"t0 {inc.get('t0')}  resolved {inc.get('resolved_at') or '-'}  recover {recover}\n")
    for e in events:
        ts = when(e["ts"])
        offset = f"+{minutes(t0, ts)}" if ts and t0 else ""
        clock = ts.strftime("%H:%M:%S") if ts else ""
        print(
            f"#{e['seq']:<4} {clock:<8} {offset:<11} {e['type']:<20} {one_line(describe(e), 200)}"
        )
    return 0


def write_postmortem(iid: str) -> int:
    text = get(f"/incidents/{iid}/postmortem", raw=True)
    out = ROOT / "reports" / f"{iid}.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text(text)
    print(f"wrote {out.relative_to(ROOT)}")
    return 0


def main(argv: list[str]) -> int:
    try:
        if argv == ["list"]:
            return list_incidents()
        if len(argv) == 2 and argv[0] == "show" and argv[1]:
            return show_incident(argv[1])
        if len(argv) == 2 and argv[0] == "postmortem" and argv[1]:
            return write_postmortem(argv[1])
        print(__doc__)
        return 2
    except Abort as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
