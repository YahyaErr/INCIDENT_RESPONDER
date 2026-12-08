#!/usr/bin/env python3
"""Check that scenarios fire their expected alerts in time (stdlib only).

    verify-scenario.py S03 [S07 ...]   |   verify-scenario.py --all

Per scenario: soft reset -> start k6 load -> wait for steady traffic -> inject -> poll
Prometheus alerts until every expected alert fired or its limit passed -> print what fired and
when -> stop load -> soft reset. --all ends with a summary table; exit 1 if any check failed.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RATE = os.environ.get("RATE", "20")
LOAD_NAME = "incident-responder-verify-load"
POLL = 10


def dotenv() -> dict[str, str]:
    """Settings from .env plus the host's secrets (secrets/host.env, make secrets)."""
    out = {}
    for path in (ROOT / ".env", ROOT / "secrets" / "host.env"):
        for line in path.read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                out[key.strip()] = value.strip()
    return out


ENV = dotenv()
CHAOS = f"http://127.0.0.1:{ENV.get('CHAOS_PORT', '8090')}"
PROM = f"http://127.0.0.1:{ENV.get('PROMETHEUS_PORT', '9090')}"


def http(method: str, url: str, timeout: float = 30) -> tuple[int, object]:
    req = urllib.request.Request(url, method=method)
    if url.startswith(CHAOS):
        req.add_header("X-Chaos-Token", ENV["CHAOS_TOKEN"])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def prom(query: str) -> list[dict]:
    _, body = http("GET", f"{PROM}/api/v1/query?" + urllib.parse.urlencode({"query": query}))
    return body["data"]["result"]


def firing() -> list[dict]:
    _, body = http("GET", f"{PROM}/api/v1/alerts")
    return [a for a in body["data"]["alerts"] if a["state"] == "firing"]


def alert_key(labels: dict) -> str:
    return f"{labels['alertname']}{{service={labels.get('service', '')}}}"


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def soft_reset() -> bool:
    status, report = http("POST", f"{CHAOS}/reset", timeout=900)
    actions = report.get("actions", [])
    log(f"soft reset: ok={report.get('ok')} in {report.get('seconds')}s, {len(actions)} action(s)")
    for a in actions:
        print(f"    - {a}")
    if status != 200:
        print(f"    unhealthy={report.get('unhealthy')} alerts={report.get('alerts')}")
    return status == 200


def compose(*args: str) -> list[str]:
    return [
        "docker",
        "compose",
        "--env-file",
        ".env",
        "-f",
        "docker-compose.yml",
        "-f",
        "docker-compose.observability.yml",
        "-f",
        "docker-compose.tooling.yml",
        "-f",
        "docker-compose.responder.yml",
        *args,
    ]


def start_load() -> None:
    stop_load()
    subprocess.run(
        compose(
            "--profile",
            "load",
            "run",
            "-d",
            "--rm",
            "--no-deps",
            "--name",
            LOAD_NAME,
            "-e",
            f"RATE={RATE}",
            "-e",
            "DURATION=30m",
            "k6",
        ),
        cwd=ROOT,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    log(f"load started (k6, {RATE} rps); waiting for steady traffic")
    wait_for_traffic(time.time(), settle=60)


def load_running() -> bool:
    r = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", LOAD_NAME],
        capture_output=True,
        text=True,
    )
    return r.stdout.strip() == "true"


def wait_for_traffic(started: float, settle: int) -> None:
    """Wait until k6 finished its setup (refund iterations only start after it), then `settle`
    seconds more. Only counts refunds after `started`: a previous run's rate1m lingers."""
    window = 30
    deadline = started + 300
    while time.time() < deadline:
        if not load_running():
            raise SystemExit("k6 load container is not running")
        if time.time() - started > window + 5 and prom(
            f'sum(increase(http_requests_total{{service="payments", route="/refund"}}[{window}s]))'
            " > 0"
        ):
            break
        time.sleep(5)
    else:
        raise SystemExit("k6 setup did not finish within 5 minutes")
    time.sleep(settle)
    # k6's setup creates thousands of orders at once; wait until their notifications have drained
    # and nothing is pending, so no alert caused by the warm-up lands after the inject (the setup
    # of a 60m run leaves ~4000 jobs, ~5 min to drain).
    print("    waiting for the warm-up backlog to drain ...", flush=True)
    deadline = time.time() + 900
    while time.time() < deadline:
        if not load_running():
            raise SystemExit("k6 load container stopped during warm-up")
        _, body = http("GET", f"{PROM}/api/v1/alerts")
        noisy = [a for a in body["data"]["alerts"] if a["labels"].get("severity") != "info"]
        if not noisy and prom('max(redis_key_size{key="notifications"}) < 100'):
            return
        time.sleep(5)
    raise SystemExit("alerts still pending or queue not drained 15 minutes after warm-up")


def stop_load() -> None:
    subprocess.run(
        ["docker", "rm", "-f", LOAD_NAME],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def parse_time(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def mmss(seconds: float) -> str:
    return f"{int(seconds // 60)}:{int(seconds % 60):02d}"


def verify(sid: str) -> dict:
    status, scenario = http("GET", f"{CHAOS}/scenarios/{sid}")
    if status != 200:
        raise SystemExit(f"unknown scenario {sid}: {scenario}")
    print(f"\n=== {sid}: {scenario['title']} ===", flush=True)
    result = {"id": sid, "title": scenario["title"], "alerts": [], "ok": False, "error": ""}
    if not soft_reset():
        result["error"] = "soft reset before inject failed"
        return result
    start_load()
    try:
        # Alerts already firing before the inject (e.g. ServiceRestarted from the reset).
        before = {alert_key(a["labels"]) for a in firing()}
        status, body = http("POST", f"{CHAOS}/scenarios/{sid}/inject")
        if status != 200:
            result["error"] = f"inject failed: {body}"
            return result
        run_id = body["run_id"]
        log(f"injected, run {run_id}")
        start = None
        while start is None:
            _, run = http("GET", f"{CHAOS}/runs/{run_id}")
            if run["status"] == "failed":
                result["error"] = f"inject step failed: {run['error']}"
                return result
            if run["incident_start"]:
                start = parse_time(run["incident_start"])
            else:
                time.sleep(2)
        expected = scenario["expected_alerts"]
        fired: dict[int, float] = {}
        others: dict[str, float] = {}
        limit = max(e["within_minutes"] for e in expected) * 60 + POLL
        while time.time() - start < limit and len(fired) < len(expected):
            _, run = http("GET", f"{CHAOS}/runs/{run_id}")
            if run["status"] == "failed":
                result["error"] = f"inject step failed: {run['error']}"
                break
            alerts = firing()
            elapsed = time.time() - start
            for alert in alerts:
                labels = alert["labels"]
                matched = False
                for i, e in enumerate(expected):
                    if labels["alertname"] == e["name"] and (
                        e["service"] is None or labels.get("service") == e["service"]
                    ):
                        matched = True
                        if i not in fired:
                            fired[i] = elapsed
                            log(
                                f"FIRED {e['name']}{{service={labels.get('service')}}} "
                                f"at {mmss(elapsed)}"
                            )
                if not matched:
                    key = alert_key(labels)
                    if key not in others and key not in before:
                        others[key] = elapsed
                        log(f"also firing: {key} at {mmss(elapsed)}")
            time.sleep(POLL)
        for i, e in enumerate(expected):
            at = fired.get(i)
            ok = at is not None and at <= e["within_minutes"] * 60
            result["alerts"].append({**e, "at": at, "ok": ok})
        result["others"] = others
        result["ok"] = not result["error"] and all(a["ok"] for a in result["alerts"])
    finally:
        stop_load()
        log("load stopped")
        if not soft_reset():
            result["error"] = (
                result["error"] + "; " if result["error"] else ""
            ) + "reset after failed"
            result["ok"] = False
    print(f"--- {sid}: {'PASS' if result['ok'] else 'FAIL'} {result['error']}")
    for a in result["alerts"]:
        at = mmss(a["at"]) if a["at"] is not None else "never"
        print(
            f"    {'ok  ' if a['ok'] else 'FAIL'} {a['name']}{{service={a['service']}}}"
            f" fired at {at} (limit {a['within_minutes']}m)"
        )
    for key, at in sorted(result.get("others", {}).items(), key=lambda kv: kv[1]):
        print(f"    also {key} at {mmss(at)}")
    return result


def main() -> int:
    args = sys.argv[1:]
    if not args:
        raise SystemExit(__doc__)
    if args == ["--all"]:
        _, items = http("GET", f"{CHAOS}/scenarios")
        args = [s["id"] for s in items]
    results = [verify(sid) for sid in args]
    if len(results) > 1:
        print("\n| id | result | expected alerts (fired at / limit) | title |")
        print("|---|---|---|---|")
        for r in results:
            alerts = (
                "; ".join(
                    f"{a['name']}"
                    f"{'(' + a['service'] + ')' if a['service'] else ''} "
                    f"{mmss(a['at']) if a['at'] is not None else 'never'}/{a['within_minutes']:g}m"
                    for a in r["alerts"]
                )
                or r["error"]
            )
            print(f"| {r['id']} | {'PASS' if r['ok'] else 'FAIL'} | {alerts} | {r['title']} |")
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
