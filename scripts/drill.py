#!/usr/bin/env python3
"""Human drills (stdlib only). See docs/drills.md.

drill.py start [ID]   soft reset, start load, inject a random (or the given) scenario
                      without saying which, record the start
drill.py done         check resolved_when, record time-to-resolve from the first alert,
                      append to eval/human_baseline.csv, then reveal the answer
"""

import csv
import json
import os
import random
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib  # noqa: E402

vs = importlib.import_module("verify-scenario")

ROOT = vs.ROOT
STATE = ROOT / ".drill.json"
CSV = ROOT / "eval" / "human_baseline.csv"
LOAD_NAME = "incident-responder-drill-load"
STEP = 15
FIELDS = [
    "date",
    "run_id",
    "scenario_id",
    "category",
    "difficulty",
    "incident_start",
    "first_alert_at",
    "first_alert",
    "resolved",
    "resolved_at",
    "time_to_resolve_s",
    "time_to_done_s",
    "expected_outcome",
    "outcome",
    "diagnosis",
]


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


# Prometheus refuses range queries over 11,000 points per series: query long drills in chunks.
CHUNK_POINTS = 10_000


def prom_range(query: str, start: float, end: float) -> list[dict]:
    """Series for start, start + STEP, ... <= end; a series may appear once per chunk."""
    out: list[dict] = []
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(end, chunk_start + (CHUNK_POINTS - 1) * STEP)
        params = {"query": query, "start": chunk_start, "end": chunk_end, "step": STEP}
        url = f"{vs.PROM}/api/v1/query_range?" + vs.urllib.parse.urlencode(params)
        _, body = vs.http("GET", url)
        if body.get("status") != "success":
            raise SystemExit(f"Prometheus query failed: {body}")
        out.extend(body["data"]["result"])
        chunk_start = chunk_end + STEP
    return out


def steps_true(query: str, start: float, end: float) -> set[float]:
    """Evaluation timestamps (aligned to STEP) at which the query returned a sample."""
    out: set[float] = set()
    for series in prom_range(query, start, end):
        out |= {float(t) for t, _ in series["values"]}
    return out


def start(sid: str | None) -> int:
    if STATE.exists():
        raise SystemExit("A drill is already running: finish it with `make drill-done`.")
    _, items = vs.http("GET", f"{vs.CHAOS}/scenarios")
    ids = [s["id"] for s in items]
    if sid and sid not in ids:
        raise SystemExit(f"unknown scenario {sid}")
    sid = sid or random.choice(ids)
    print("Resetting to the baseline ...", flush=True)
    status, report = vs.http("POST", f"{vs.CHAOS}/reset", timeout=900)
    if status != 200:
        raise SystemExit(
            f"soft reset failed: unhealthy={report.get('unhealthy')} alerts={report.get('alerts')}"
        )
    vs.LOAD_NAME = LOAD_NAME
    duration = os.environ.get("DRILL_DURATION", "60m")
    print(f"Starting load ({vs.RATE} rps for {duration}) ...", flush=True)
    vs.stop_load()
    started = time.time()
    vs.subprocess.run(
        vs.compose(
            "--profile",
            "load",
            "run",
            "-d",
            "--rm",
            "--no-deps",
            "--name",
            LOAD_NAME,
            "-e",
            f"RATE={vs.RATE}",
            "-e",
            f"DURATION={duration}",
            "k6",
        ),
        cwd=ROOT,
        check=True,
        stdout=vs.subprocess.DEVNULL,
        stderr=vs.subprocess.DEVNULL,
    )
    vs.wait_for_traffic(started, settle=30)
    status, body = vs.http("POST", f"{vs.CHAOS}/scenarios/{sid}/inject")
    if status != 200:
        raise SystemExit(f"could not start the drill: {body}")
    STATE.write_text(json.dumps({"run_id": body["run_id"], "started": time.time()}))
    print(
        f"\nDrill started at {time.strftime('%H:%M:%S')}. Something will go wrong in the next "
        "minutes (it may take a while to show)."
    )
    print(
        f"Respond as on-call: Grafana http://localhost:{vs.ENV.get('GRAFANA_PORT', '3000')}, "
        "alerts in Grafana/Alertmanager, "
        "`make deploys`, docker compose, psql. Rules: docs/drills.md"
    )
    print("When you have resolved it (or mitigated / escalated it), run: make drill-done")
    return 0


def ask(prompt: str, env: str, choices: list[str] | None = None) -> str:
    value = os.environ.get(env, "").strip()
    if value or not sys.stdin.isatty():
        return value
    while True:
        value = input(prompt).strip()
        if not choices or value in choices or not value:
            return value
        print(f"  one of: {', '.join(choices)}")


def done() -> int:
    if not STATE.exists():
        raise SystemExit("No drill running (start one with `make drill`).")
    state = json.loads(STATE.read_text())
    _, run = vs.http("GET", f"{vs.CHAOS}/runs/{state['run_id']}")
    if not run.get("incident_start"):
        raise SystemExit(f"run not started yet (status {run.get('status')}); try again shortly")
    scenario = run["scenario"]
    now = time.time()
    t0 = vs.parse_time(run["incident_start"])

    # Before revealing anything: what did the responder conclude?
    outcomes = ["resolve", "mitigate_and_escalate", "escalate_only"]
    outcome = ask(f"Your outcome ({'/'.join(outcomes)}): ", "outcome", outcomes)
    diagnosis = ask("Your diagnosis (service + cause, one line): ", "diagnosis")

    # First alert: earliest non-info firing alert since the incident start.
    first_at, first_name = None, ""
    for series in prom_range('ALERTS{alertstate="firing", severity!="info"}', t0, now):
        ts = float(series["values"][0][0])
        if first_at is None or ts < first_at:
            first_at = ts
            first_name = f"{series['metric']['alertname']}({series['metric'].get('service', '')})"

    # resolved_when: true at every step of the last for_minutes; resolved_at = start of the
    # trailing run of true steps.
    rw = scenario["resolved_when"]
    since = first_at or t0
    ok_steps = {round(t) for t in steps_true(rw["promql"], since, now)}
    # Prometheus evaluates a range query at since, since + STEP, ... <= now.
    grid = [since + k * STEP for k in range(int((now - since) // STEP) + 1)]
    resolved_at = None
    for t in reversed(grid):
        if round(t) not in ok_steps:
            break
        resolved_at = t
    resolved = resolved_at is not None and grid[-1] - resolved_at >= rw["for_minutes"] * 60
    ttr = round(resolved_at - first_at) if resolved and first_at else ""

    row = {
        "date": iso(now),
        "run_id": state["run_id"],
        "scenario_id": scenario["id"],
        "category": scenario["category"],
        "difficulty": scenario["difficulty"],
        "incident_start": run["incident_start"],
        "first_alert_at": iso(first_at) if first_at else "",
        "first_alert": first_name,
        "resolved": "yes" if resolved else "no",
        "resolved_at": iso(resolved_at) if resolved else "",
        "time_to_resolve_s": ttr,
        "time_to_done_s": round(now - first_at) if first_at else "",
        "expected_outcome": scenario["expected_outcome"],
        "outcome": outcome,
        "diagnosis": diagnosis,
    }
    # record=0: an assisted or tooling run (not a human baseline), checked but not recorded.
    recorded = os.environ.get("record", "") not in ("0", "no", "false")
    if recorded:
        new = not CSV.exists() or CSV.stat().st_size == 0
        with CSV.open("a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            if new:
                writer.writeheader()
            writer.writerow(row)
    vs.LOAD_NAME = LOAD_NAME
    vs.stop_load()
    STATE.unlink()

    m = vs.mmss
    print(f"\n=== Drill result: {scenario['id']} - {scenario['title']} ===")
    print(
        f"first alert:     {first_name or 'none'}"
        f"{' at +' + m(first_at - t0) if first_at else ''} after the start"
    )
    print(
        f"resolved_when:   {'met' if resolved else 'NOT met'} ({rw['promql']} for "
        f"{rw['for_minutes']}m)"
    )
    if resolved and first_at:
        print(f"time to resolve: {m(resolved_at - first_at)} from the first alert")
    if first_at:
        print(f"time to done:    {m(now - first_at)} from the first alert")
    gt = scenario["ground_truth"]
    print(f"\nground truth:    {gt['service']} / {gt['category']}")
    print(f"  mechanism:     {gt['mechanism']}")
    print(f"  trigger:       {gt['trigger']}")
    print(f"expected outcome: {scenario['expected_outcome']} (yours: {outcome or '-'})")
    print("valid fixes:")
    for fix in scenario["valid_fixes"]:
        print(f"  - {fix}")
    if scenario["traps"]:
        print("traps:")
        for trap in scenario["traps"]:
            print(f"  - {trap}")
    if scenario.get("notes"):
        print(f"notes: {scenario['notes']}")
    where = f"recorded in {CSV.relative_to(ROOT)}" if recorded else "not recorded (record=0)"
    print(
        f"\n{where}; load stopped. `make soft-reset` restores the "
        "baseline (the next `make drill` does it anyway)."
    )
    return 0


def main() -> int:
    args = sys.argv[1:]
    if args[:1] == ["start"]:
        return start(args[1] if len(args) > 1 and args[1] else None)
    if args == ["done"]:
        return done()
    raise SystemExit(__doc__)


if __name__ == "__main__":
    sys.exit(main())
