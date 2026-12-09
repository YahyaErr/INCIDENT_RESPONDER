#!/usr/bin/env python3
"""Live test of the executor's gate (make test-executor). Runs on the host; every call is made from
INSIDE the responder container with its tools, against the production executor.

The calls need signed tokens that the normal flow never produces (expired, for an unknown service,
for a rollback the dry run refuses), so this script lists the test tokens it wants, asks ONCE on
the terminal ("Sign N test tokens ...? [y/N]"), and signs them with the approver key for a
dedicated incident id (test-executor-<time>). Issued jtis go to secrets/approver/issued.jsonl.

Cases and expected status:
  no token 401, expired 401, wrong params 403, replay 409, unknown service 422, unknown config key
  422, two concurrent actions on one service 423 (a real restart holds the lock), third restart in
  the window 429, rollback across a release migration 409 "requires escalation" (injects the
  orders release with a migration through the chaos injector, then soft-resets).

Real effects: two restarts of one service (picked among those with no restart in the window), an
orders release deployed and reverted by the injector's soft reset.
"""

import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import approve  # noqa: E402  (same signing code as make approve)

COMPOSE = os.environ["COMPOSE"].split()
CANDIDATES = ["notifier", "inventory", "payments", "orders", "gateway"]


def env_file(path: Path) -> dict:
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


ENV = env_file(ROOT / ".env") | env_file(ROOT / "secrets" / "host.env")
CHAOS = f"http://127.0.0.1:{ENV.get('CHAOS_PORT', '8090')}"


def chaos(method: str, path: str, timeout: float = 60) -> tuple[int, dict]:
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        CHAOS + path, method=method, headers={"X-Chaos-Token": ENV["CHAOS_TOKEN"]}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def in_responder(*args: str, background: bool = False):
    cmd = [*COMPOSE, "exec", "-T", "responder", *args]
    if background:
        return subprocess.Popen(
            cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=600)


def act(action: str, params: dict, incident: str, token: str | None = None, dry: bool = False):
    args = ["act", action, json.dumps(params), "--incident", incident]
    args += ["--dry-run"] if dry else ["--token", token]
    return in_responder(*args)


def first_line(out: str) -> str:
    return (out.strip().splitlines() or [""])[0]


def status_of(out: str) -> str:
    line = first_line(out)
    return line.split()[1] if line.startswith("HTTP ") else "?"


def pick_service(incident: str) -> str:
    """A service whose restart window is empty (dry run 'rate.recent' == 0)."""
    for svc in CANDIDATES:
        r = act("restart", {"service": svc}, incident, dry=True)
        if status_of(r.stdout) == "200" and '"recent": 0' in r.stdout:
            return svc
    raise SystemExit("no service without a recent restart; retry in 30 minutes")


def main() -> int:
    if not approve.KEY.exists():
        raise SystemExit("no approver key: run make keys")
    incident = "test-executor-" + datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    svc = pick_service(incident)
    other = "payments" if svc != "payments" else "inventory"
    plans = {
        "expired": ("restart", {"service": svc}, {"expired": True}),
        "wrong_params": ("restart", {"service": svc}, {}),
        "unknown_service": ("restart", {"service": "deployer"}, {}),
        "unknown_key": ("set_config", {"service": svc, "key": "DATABASE_URL", "value": "x"}, {}),
        "restart_1": ("restart", {"service": svc}, {}),
        "concurrent": ("set_config", {"service": svc, "key": "LOG_LEVEL", "value": "INFO"}, {}),
        "restart_2": ("restart", {"service": svc}, {}),
        "restart_3": ("restart", {"service": svc}, {}),
        "rollback_migration": ("rollback", {"service": "orders", "tag": "1.0.0"}, {}),
    }
    print(f"test incident: {incident}; restart target: {svc}\n")
    print("Test tokens to sign (approver key, valid 5 minutes, single use):")
    for name, (action, params, opt) in plans.items():
        note = " (already expired)" if opt.get("expired") else ""
        print(f"  {name:<19} {action:<11} {json.dumps(params)}{note}")
    print("Real effects: 2 restarts of", svc, "+ an orders release deployed and soft-reset.")
    if not approve.ask(f"\nSign these {len(plans)} test tokens for {incident}? [y/N] "):
        print("not approved; nothing signed, nothing called.")
        return 1
    approver = os.environ.get("APPROVE_APPROVER") or os.environ.get("USER", "tester")
    key = approve.KEY.read_bytes()
    now = int(time.time())
    tokens = {}
    with open(approve.ISSUED, "a") as log:
        for name, (action, params, opt) in plans.items():
            claims = approve.build_claims(action, incident, params, approver, now)
            if opt.get("expired"):
                claims["iat"], claims["exp"] = now - 400, now - 100
            tokens[name] = approve.sign(claims, key)
            log.write(
                json.dumps(
                    {
                        **{
                            k: claims[k]
                            for k in ("jti", "action", "params_hash", "incident_id", "approver")
                        },
                        "test": name,
                    }
                )
                + "\n"
            )

    results = []

    def record(case: str, want: str, out: str) -> None:
        got = status_of(out)
        results.append((case, want, got, first_line(out)[:110]))
        print(f"{'PASS' if got == want else 'FAIL'}  {want} {case:<34} {first_line(out)[:110]}")

    # 401: no token at all (the raw API; act always sends one) and an expired token.
    r = in_responder(
        "python3",
        "-c",
        "import json,os,urllib.request,urllib.error\n"
        "req=urllib.request.Request(os.environ['EXECUTOR_URL']+'/actions/restart',"
        f"data=json.dumps({{'incident_id':'{incident}','service':'{svc}'}}).encode(),"
        "headers={'Content-Type':'application/json'},method='POST')\n"
        "try: urllib.request.urlopen(req,timeout=10)\n"
        "except urllib.error.HTTPError as e: print('HTTP',e.code,json.load(e)['reason'])",
    )
    record("no token", "401", r.stdout)
    record(
        "expired token", "401", act("restart", {"service": svc}, incident, tokens["expired"]).stdout
    )
    # 403: a valid token for svc, sent for another service.
    record(
        "wrong params",
        "403",
        act("restart", {"service": other}, incident, tokens["wrong_params"]).stdout,
    )
    # 422: signed, but the policy does not allow it.
    record(
        "unknown service",
        "422",
        act(*plans["unknown_service"][:2], incident, tokens["unknown_service"]).stdout,
    )
    record(
        "unknown config key",
        "422",
        act(*plans["unknown_key"][:2], incident, tokens["unknown_key"]).stdout,
    )
    # 423: a second real action on svc while a real restart holds its lock.
    first = in_responder(
        "act",
        "restart",
        json.dumps({"service": svc}),
        "--incident",
        incident,
        "--token",
        tokens["restart_1"],
        background=True,
    )
    time.sleep(1.5)
    record(
        "concurrent action on one service",
        "423",
        act(*plans["concurrent"][:2], incident, tokens["concurrent"]).stdout,
    )
    out1, _ = first.communicate(timeout=300)
    record("restart 1 (holds the lock)", "200", out1)
    # 409: the same token again.
    record(
        "replay of restart 1",
        "409",
        act("restart", {"service": svc}, incident, tokens["restart_1"]).stdout,
    )
    # 429: third restart in the window.
    record(
        "restart 2", "200", act("restart", {"service": svc}, incident, tokens["restart_2"]).stdout
    )
    record(
        "restart 3 in the window",
        "429",
        act("restart", {"service": svc}, incident, tokens["restart_3"]).stdout,
    )

    # 409 requires escalation: orders on a release with a migration, rollback to 1.0.0.
    print("\ninjecting the orders release with a migration ...", flush=True)
    status, body = chaos("POST", "/scenarios/S15/inject")
    if status != 200:
        raise SystemExit(f"inject failed: {body}")
    deadline = time.time() + 180
    while time.time() < deadline:
        r = act("rollback", {"service": "orders", "tag": "1.0.0"}, incident, dry=True)
        if "requires escalation" in r.stdout:
            break
        time.sleep(3)
    record(
        "rollback across a migration",
        "409",
        act(
            "rollback",
            {"service": "orders", "tag": "1.0.0"},
            incident,
            tokens["rollback_migration"],
        ).stdout,
    )
    print("soft reset (back to the baseline) ...", flush=True)
    status, report = chaos("POST", "/reset", timeout=900)
    print(f"soft reset: HTTP {status}")

    print("\n=== test-executor summary ===")
    print(f"{'case':<34} {'want':<5} {'got':<5}")
    for case, want, got, _ in results:
        print(f"{case:<34} {want:<5} {got:<5} {'ok' if want == got else 'MISMATCH'}")
    failed = [r for r in results if r[1] != r[2]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    r = in_responder(
        "python3",
        "-c",
        "import json,os,urllib.request;"
        "print(urllib.request.urlopen(os.environ['EXECUTOR_URL']+'/audit/verify').read().decode())",
    )
    print("audit chain:", r.stdout.strip())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
