#!/usr/bin/env python3
"""Responder toolbox: the only commands available inside the responder container.

    q '<promql>' [window]                 Prometheus (instant, or a range over the last window)
    logs '<logql>' [window]               Loki (default window 15m)
    changes [window]                      deploys, config changes, scaling, flag changes (2h)
    alerts                                firing and pending alerts (Prometheus ALERTS)
    db sessions | detail <app> | locks | long-tx [seconds]
    act <action> '<json>' --incident <id> --dry-run
    act <action> '<json>' --incident <id> --token <token>

Reads go to READ_GATEWAY_URL, actions to EXECUTOR_URL; nothing else is reachable from here.
One file, standard library only; each command is a symlink to it (dispatch on argv[0]).
"""

import json
import os
import re
import shlex
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

GATEWAY = os.environ.get("READ_GATEWAY_URL", "http://read-gateway:8080").rstrip("/")
EXECUTOR = os.environ.get("EXECUTOR_URL", "http://executor:8092").rstrip("/")
RESPONDER_ID = os.environ.get("RESPONDER_ID", "responder")
ACTIONS = ("restart", "rollback", "scale", "set_config", "toggle_flag", "pg_terminate")
WINDOW = re.compile(r"^(\d+)([smhd])$")
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


class Fail(Exception):
    pass


def window_seconds(text: str) -> int:
    m = WINDOW.match(text or "")
    if not m:
        raise Fail(f"window must look like 30s, 15m, 2h or 1d (got {text!r})")
    return int(m[1]) * UNITS[m[2]]


def http(method: str, url: str, body=None, headers=None, timeout: float = 40) -> tuple[int, object]:
    data = None if body is None else json.dumps(body).encode()
    h = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    except OSError as exc:
        raise Fail(f"{method} {url.split('?')[0]}: {exc}") from exc
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw.decode(errors="replace")


def get(path: str, **params) -> object:
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    status, body = http("GET", f"{GATEWAY}{path}" + (f"?{query}" if query else ""))
    if status != 200:
        detail = body.get("error") or body if isinstance(body, dict) else str(body)[:300]
        raise Fail(f"HTTP {status}: {detail}")
    return body


def ts(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), UTC).strftime("%H:%M:%S")


def labels_text(metric: dict) -> str:
    name = metric.get("__name__", "")
    rest = ", ".join(f'{k}="{v}"' for k, v in sorted(metric.items()) if k != "__name__")
    return f"{name}{{{rest}}}" if rest or not name else name


def fmt(value: str) -> str:
    try:
        x = float(value)
    except ValueError:
        return value
    return f"{x:.6g}"


def print_prom(data: dict) -> None:
    kind, result = data["resultType"], data["result"]
    if kind == "scalar":
        print(fmt(result[1]))
        return
    if kind == "string":
        print(result[1])
        return
    if not result:
        print("(no data)")
        return
    for series in result:
        if kind == "vector":
            print(f"{fmt(series['value'][1]):>12}  {labels_text(series['metric'])}")
        else:
            values = [float(v) for _, v in series["values"]]
            first, last = series["values"][0], series["values"][-1]
            print(labels_text(series["metric"]))
            print(
                f"    {ts(first[0])}..{ts(last[0])}  points={len(values)}  first={fmt(first[1])}"
                f"  last={fmt(last[1])}  min={min(values):.6g}  max={max(values):.6g}"
            )


# ------------------------------------------------------------------ commands -----------------


def cmd_q(args: list[str]) -> int:
    if not args or len(args) > 2:
        raise Fail("usage: q '<promql>' [window]")
    if len(args) == 1:
        body = get("/prom/api/v1/query", query=args[0])
    else:
        w = window_seconds(args[1])
        end = time.time()
        step = max(5, w // 60)
        body = get("/prom/api/v1/query_range", query=args[0], start=end - w, end=end, step=step)
    print_prom(body["data"])
    return 0


def log_line(line: str) -> str:
    try:
        rec = json.loads(line)
    except ValueError:
        return line.rstrip()
    if not isinstance(rec, dict):
        return line.rstrip()
    parts = [rec.get("level", ""), rec.get("msg", "")]
    err = rec.get("error")
    if isinstance(err, dict):
        parts.append(f"[{err.get('type')}: {err.get('message')}]")
    for key in ("route", "status", "duration_ms", "trace_id"):
        if key in rec:
            parts.append(f"{key}={rec[key]}")
    return " ".join(str(p) for p in parts if p != "")


def cmd_logs(args: list[str]) -> int:
    if not args or len(args) > 2:
        raise Fail("usage: logs '<logql>' [window]   (default window 15m)")
    w = window_seconds(args[1] if len(args) == 2 else "15m")
    end = time.time()
    body = get(
        "/loki/loki/api/v1/query_range",
        query=args[0],
        start=int((end - w) * 1e9),
        end=int(end * 1e9),
        limit=200,
        direction="backward",
    )
    data = body["data"]
    if data["resultType"] == "matrix":
        print_prom(data)
        return 0
    rows = []
    for stream in data["result"]:
        svc = stream["stream"].get("service", "?")
        for t, line in stream["values"]:
            rows.append((int(t), svc, line))
    if not rows:
        print("(no log lines)")
        return 0
    rows.sort()
    for t, svc, line in rows:
        print(f"{ts(t / 1e9)} {svc:<13} {log_line(line)}")
    if len(rows) >= 200:
        print("(200 lines shown: narrow the query or the window)")
    return 0


def cmd_changes(args: list[str]) -> int:
    if len(args) > 1:
        raise Fail("usage: changes [window]   (default 2h)")
    since = args[0] if args else "2h"
    window_seconds(since)
    body = get("/changes", since=since)
    if not body["changes"]:
        print(f"(no changes in the last {since})")
    for c in body["changes"]:
        extra = []
        if "status" in c:
            extra.append(f"[{c['status']}, health={c.get('health')}]")
        if c.get("migrations"):
            extra.append("migrations=" + ",".join(c["migrations"]))
        if c.get("config_diff"):
            extra.append("diff=" + json.dumps(c["config_diff"]))
        print(
            c["time"],
            c["kind"].ljust(12),
            (c.get("service") or "-").ljust(13),
            str(c.get("actor")).ljust(12),
            c.get("message", ""),
            *extra,
        )
    for note in body.get("notes", []):
        print("note:", note)
    return 0


def cmd_alerts(args: list[str]) -> int:
    if args:
        raise Fail("usage: alerts")
    alerts = get("/prom/api/v1/query", query="ALERTS")["data"]["result"]
    since = get("/prom/api/v1/query", query="ALERTS_FOR_STATE")["data"]["result"]
    active = {}
    for s in since:
        key = tuple(sorted((k, v) for k, v in s["metric"].items() if k != "__name__"))
        active[key] = float(s["value"][1])
    if not alerts:
        print("(no firing or pending alerts)")
        return 0
    rows = []
    for a in alerts:
        m = a["metric"]
        key = tuple(sorted((k, v) for k, v in m.items() if k not in ("__name__", "alertstate")))
        rows.append(
            (
                m.get("alertstate", ""),
                m.get("alertname", ""),
                m.get("service", "-"),
                m.get("severity", "-"),
                m.get("category", "-"),
                ts(active[key]) if key in active else "?",
            )
        )
    rows.sort(key=lambda r: (r[0] != "firing", r[5]))
    print(f"{'STATE':<8} {'ALERT':<26} {'SERVICE':<14} {'SEVERITY':<9} {'CATEGORY':<16} SINCE")
    for r in rows:
        print(f"{r[0]:<8} {r[1]:<26} {r[2]:<14} {r[3]:<9} {r[4]:<16} {r[5]}")
    return 0


def table(rows: list[dict], cols: list[str]) -> None:
    if not rows:
        print("(none)")
        return
    cells = [[("" if r.get(c) is None else str(r.get(c))) for c in cols] for r in rows]
    widths = [min(60, max(len(c), *(len(x[i]) for x in cells))) for i, c in enumerate(cols)]
    print("  ".join(c.upper().ljust(w) for c, w in zip(cols, widths, strict=True)))
    for row in cells:
        print(
            "  ".join(v.replace("\n", " ")[:w].ljust(w) for v, w in zip(row, widths, strict=True))
        )


def cmd_db(args: list[str]) -> int:
    usage = "usage: db sessions | db detail <application> | db locks | db long-tx [seconds]"
    if not args:
        raise Fail(usage)
    sub, rest = args[0], args[1:]
    if sub == "sessions" and not rest:
        body = get("/db/sessions")
        print(f"client sessions: {body['total']}")
        table(
            body["groups"],
            ["application_name", "state", "count", "max_state_age_seconds", "max_xact_age_seconds"],
        )
    elif sub == "detail" and len(rest) == 1:
        body = get("/db/sessions/detail", application_name=rest[0])
        print(f"{body['application_name']}: {body['count']} sessions")
        table(
            body["sessions"],
            ["pid", "role", "state", "backend_start", "xact_age_seconds", "wait_event", "query"],
        )
    elif sub == "locks" and not rest:
        body = get("/db/locks")
        print(f"blocked sessions: {body['blocked']}")
        for lock in body["locks"]:
            print(json.dumps(lock, indent=2))
    elif sub == "long-tx" and len(rest) <= 1:
        body = get("/db/long-transactions", min_seconds=rest[0] if rest else "30")
        print(f"transactions open longer than {body['min_seconds']}s: {body['count']}")
        table(
            body["transactions"],
            ["pid", "application_name", "state", "xact_age_seconds", "query"],
        )
    else:
        raise Fail(usage)
    return 0


def approve_command(action: str, incident: str, params: dict) -> str:
    compact = json.dumps(params, separators=(",", ":"))
    return (
        f"make approve action={action} incident={shlex.quote(incident)} "
        f"params={shlex.quote(compact)}"
    )


def parse_act(args: list[str]) -> dict:
    usage = (
        "usage: act <action> '<json>' --incident <id> --dry-run\n"
        "       act <action> '<json>' --incident <id> --token <token>"
    )
    if len(args) < 2:
        raise Fail(usage)
    action, raw, rest = args[0], args[1], args[2:]
    out: dict = {"action": action, "incident": None, "dry_run": False, "token": None}
    i = 0
    while i < len(rest):
        if rest[i] == "--dry-run":
            out["dry_run"] = True
            i += 1
        elif rest[i] in ("--incident", "--token") and i + 1 < len(rest):
            out[rest[i][2:]] = rest[i + 1]
            i += 2
        else:
            raise Fail(usage)
    if action not in ACTIONS:
        raise Fail(f"action must be one of {', '.join(ACTIONS)}")
    if not out["incident"]:
        raise Fail("--incident is required")
    if out["dry_run"] == bool(out["token"]):
        raise Fail("give exactly one of --dry-run or --token")
    try:
        params = json.loads(raw)
    except ValueError as exc:
        raise Fail(f"params is not valid JSON: {exc}") from exc
    if not isinstance(params, dict):
        raise Fail("params must be a JSON object")
    if "incident_id" in params:
        raise Fail("give the incident with --incident, not inside the JSON")
    out["params"] = params
    return out


def cmd_act(args: list[str]) -> int:
    a = parse_act(args)
    body = {"incident_id": a["incident"], **a["params"]}
    headers = {"X-Responder-Id": RESPONDER_ID}
    url = f"{EXECUTOR}/actions/{a['action']}"
    if a["dry_run"]:
        url += "?dry_run=true"
    else:
        headers["Authorization"] = f"Bearer {a['token']}"
    status, reply = http("POST", url, body, headers, timeout=400)
    if not isinstance(reply, dict):
        raise Fail(f"HTTP {status}: {str(reply)[:300]}")
    print(f"HTTP {status} {reply.get('decision')}: {reply.get('reason')}")
    for key in ("detail", "checks", "rate", "result", "before", "after"):
        if reply.get(key) is not None:
            print(f"{key}: " + json.dumps(reply[key], indent=2))
    if reply.get("audit_id") is not None:
        print(f"audit_id: {reply['audit_id']}")
    if a["dry_run"] and status == 200:
        print("\nTo approve, a human runs on the host:")
        print("  " + approve_command(a["action"], a["incident"], a["params"]))
        print("then, with the token it prints:")
        compact = shlex.quote(json.dumps(a["params"], separators=(",", ":")))
        print(
            f"  act {a['action']} {compact} --incident {shlex.quote(a['incident'])} --token <token>"
        )
    return 0 if status == 200 else 1


COMMANDS = {
    "q": cmd_q,
    "logs": cmd_logs,
    "changes": cmd_changes,
    "alerts": cmd_alerts,
    "db": cmd_db,
    "act": cmd_act,
}


def main(argv: list[str]) -> int:
    name = os.path.basename(argv[0])
    if name not in COMMANDS:
        print(__doc__)
        return 2
    try:
        return COMMANDS[name](argv[1:])
    except Fail as exc:
        print(f"{name}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
