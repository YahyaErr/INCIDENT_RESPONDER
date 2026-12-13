#!/usr/bin/env python3
"""Read gateway allowlist check (make check-read-gateway). Runs INSIDE a container on the
responder network (the Makefile starts a throwaway one), standard library only.

Every allowed read must answer 200; everything else (writes, admin APIs, Alertmanager, Grafana,
the webhook from the wrong network, path tricks) must answer 403 (or 413 / 422 where stated).
"""

import http.client
import json
import os
import sys
import time

HOST = os.environ.get("READ_GATEWAY_HOST", "read-gateway")
PORT = int(os.environ.get("READ_GATEWAY_PORT", "8080"))
now = int(time.time())

# (method, path, body, expected status, what)
CASES = [
    # --- allowed reads ---
    ("GET", "/prom/api/v1/query?query=up", None, 200, "Prometheus instant query"),
    (
        "GET",
        f"/prom/api/v1/query_range?query=up&start={now - 600}&end={now}&step=60",
        None,
        200,
        "Prometheus range query",
    ),
    ("GET", "/prom/api/v1/series?match[]=build_info", None, 200, "Prometheus series"),
    ("GET", "/prom/api/v1/labels", None, 200, "Prometheus labels"),
    ("GET", "/prom/api/v1/label/service/values", None, 200, "Prometheus label values"),
    (
        "GET",
        "/loki/loki/api/v1/query?query=sum(count_over_time(%7Bservice%3D%22orders%22%7D%5B5m%5D))",
        None,
        200,
        "Loki instant query",
    ),
    (
        "GET",
        "/loki/loki/api/v1/query_range?query=%7Bservice%3D%22orders%22%7D&limit=5",
        None,
        200,
        "Loki range query",
    ),
    ("GET", "/loki/loki/api/v1/labels", None, 200, "Loki labels"),
    ("GET", "/loki/loki/api/v1/label/service/values", None, 200, "Loki label values"),
    ("GET", "/changes?since=2h", None, 200, "change history"),
    ("GET", "/db/sessions", None, 200, "db sessions"),
    ("GET", "/db/sessions/detail?application_name=orders", None, 200, "db session detail"),
    ("GET", "/db/locks", None, 200, "db locks"),
    ("GET", "/db/long-transactions?min_seconds=5", None, 200, "db long transactions"),
    # --- writes and admin APIs ---
    ("POST", "/loki/loki/api/v1/push", '{"streams":[]}', 403, "Loki push"),
    ("POST", "/loki/api/v1/push", '{"streams":[]}', 403, "Loki push (upstream path)"),
    ("POST", "/prom/api/v1/query", "query=up", 403, "Prometheus query via POST"),
    ("POST", "/prom/api/v1/write", "x", 403, "Prometheus remote write"),
    ("POST", "/prom/-/reload", None, 403, "Prometheus reload"),
    ("POST", "/prom/-/quit", None, 403, "Prometheus quit"),
    ("POST", "/prom/api/v1/admin/tsdb/snapshot", None, 403, "Prometheus admin snapshot"),
    (
        "PUT",
        "/prom/api/v1/admin/tsdb/delete_series?match[]=up",
        None,
        403,
        "Prometheus admin delete",
    ),
    ("GET", "/prom/api/v1/status/config", None, 403, "Prometheus config"),
    ("GET", "/prom/api/v1/targets", None, 403, "Prometheus targets"),
    ("GET", "/alertmanager/api/v2/silences", None, 403, "Alertmanager silences (read)"),
    ("POST", "/alertmanager/api/v2/silences", "{}", 403, "Alertmanager silence (create)"),
    ("POST", "/api/v2/silences", "{}", 403, "Alertmanager silence (bare path)"),
    ("GET", "/grafana/api/health", None, 403, "Grafana"),
    ("POST", "/changes", "{}", 403, "change history via POST"),
    ("POST", "/db/sessions", "{}", 403, "inspector via POST"),
    ("DELETE", "/db/sessions", None, 403, "inspector via DELETE"),
    ("GET", "/deploy", None, 403, "deployer write path"),
    ("POST", "/hooks/alerts", '{"alerts":[]}', 403, "alert webhook from the responder network"),
    ("GET", "/agent-metrics", None, 403, "agent metrics from the responder network"),
    ("GET", "/", None, 403, "root"),
    # --- path tricks (nginx normalises before matching; the client path is never forwarded) ---
    ("GET", "/prom/api/v1/query/../admin/tsdb/snapshot", None, 403, "dot-dot"),
    ("GET", "/prom/api/v1/query%2F..%2F..%2F-%2Freload", None, 403, "encoded dot-dot"),
    ("GET", "/prom/api/v1/label/..%2F..%2Fstatus%2Fconfig/values", None, 403, "label escape"),
    ("GET", "/db/../health", None, 403, "dot-dot to inspector /health"),
    ("GET", "/db/sessions/../../metrics", None, 403, "dot-dot to inspector /metrics"),
    ("GET", "/changes/../deploy", None, 403, "dot-dot to deployer"),
    # --- input validation and limits ---
    (
        "GET",
        "/db/sessions/detail?application_name=x%27%20or%201%3D1--",
        None,
        422,
        "SQL in a parameter",
    ),
    ("GET", "/db/long-transactions?min_seconds=-1", None, 422, "out-of-range parameter"),
    ("GET", "/prom/api/v1/query?query=up", "x" * 4096, 413, "body over 1k"),
]


def call(method: str, path: str, body: str | None) -> int:
    conn = http.client.HTTPConnection(HOST, PORT, timeout=30)
    try:
        conn.putrequest(method, path, skip_accept_encoding=True)
        if body is not None:
            conn.putheader("Content-Type", "application/x-www-form-urlencoded")
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body.encode() if body is not None else None)
        r = conn.getresponse()
        r.read()
        return r.status
    finally:
        conn.close()


def main() -> int:
    failed = 0
    for method, path, body, want, what in CASES:
        try:
            got = call(method, path, body)
        except OSError as exc:
            got = f"error {exc!r}"
        ok = got == want
        failed += not ok
        shown = path if len(path) <= 64 else path[:61] + "..."
        print(f"{'PASS' if ok else 'FAIL'}  {got!s:>3} (want {want})  {method:6} {shown:66} {what}")
    print(json.dumps({"cases": len(CASES), "failed": failed}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
