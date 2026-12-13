#!/usr/bin/env python3
"""Host side of `make check-responder-isolation`: the responder container's configuration, and its
environment compared with every secret value (secrets/host.env, the approver private key).
The secret values stay on the host; only the responder's env is read. Standard library only."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOWED_ENV = {
    "READ_GATEWAY_URL", "EXECUTOR_URL", "RESPONDER_ID",  # Phase 4
    "AGENT_MODE", "CATALOG_DIR", "HTTPS_PROXY", "NO_PROXY", "LANGCHAIN_TRACING_V2",  # Phase 5
    "AGENT_MODEL", "MODEL_TRIAGE", "MODEL_INVESTIGATE", "MODEL_ROOT_CAUSE", "MODEL_PLAN",
    "MODEL_POSTMORTEM", "POLICY_MIN_CONFIDENCE", "APPROVAL_TIMEOUT_MIN", "VERIFY_HOLD_MIN",
    "VERIFY_TIMEOUT_MIN",
    "OPS_DATABASE_URL", "GOOGLE_API_KEY",  # the agent's two secrets (secrets/responder.env)
}  # fmt: skip
NETWORKS = {"responder", "ops", "egress", "approval"}
# host.env names whose values the responder may hold: its ops-db role and the Gemini key.
ALLOWED_SECRETS = {"AGENT_DB_PASSWORD", "GOOGLE_API_KEY"}


def compose_project(compose: list[str]) -> str:
    out = subprocess.run(
        [*compose, "config", "--format", "json"],
        capture_output=True,
        text=True,
        check=True,
        cwd=ROOT,
    ).stdout
    return json.loads(out)["name"]


def main() -> int:
    compose = os.environ["COMPOSE"].split()
    cid = subprocess.run(
        [*compose, "ps", "-q", "responder"], capture_output=True, text=True, check=True, cwd=ROOT
    ).stdout.strip()
    if not cid:
        print("FAIL  responder container is not running (make up)")
        return 1
    info = json.loads(
        subprocess.run(
            ["docker", "inspect", cid], capture_output=True, text=True, check=True
        ).stdout
    )[0]
    hc, cfg = info["HostConfig"], info["Config"]
    results = []

    def check(cond: bool, text: str) -> None:
        results.append(cond)
        print(("PASS  " if cond else "FAIL  ") + text)

    project = compose_project(compose)
    networks = {n.removeprefix(f"{project}_") for n in info["NetworkSettings"]["Networks"]}
    check(networks == NETWORKS, f"networks: {sorted(networks)}")
    mounts = [(m.get("Destination"), m.get("RW")) for m in info["Mounts"]]
    check(mounts == [("/catalog", False)], f"mounts: {mounts} (only catalog/, read-only)")
    check(not hc.get("PortBindings"), f"published ports: {hc.get('PortBindings') or 'none'}")
    check(hc.get("ReadonlyRootfs") is True, "read-only root filesystem")
    check(hc.get("CapDrop") == ["ALL"] and not hc.get("CapAdd"), f"cap_drop={hc.get('CapDrop')}")
    check("no-new-privileges:true" in (hc.get("SecurityOpt") or []), "no-new-privileges")
    check(cfg.get("User") not in ("", "0", "root", "0:0"), f"user {cfg.get('User')}")
    check(not hc.get("Privileged"), "not privileged")

    env = subprocess.run(
        [*compose, "exec", "-T", "responder", "env"], capture_output=True, text=True, cwd=ROOT
    ).stdout
    env_vars = dict(line.split("=", 1) for line in env.splitlines() if "=" in line)
    image = json.loads(
        subprocess.run(
            ["docker", "image", "inspect", cfg["Image"]], capture_output=True, text=True, check=True
        ).stdout
    )[0]
    image_env = {e.split("=", 1)[0] for e in (image["Config"].get("Env") or [])}
    compose_env = set(env_vars) - image_env - {"HOME", "HOSTNAME", "PWD", "SHLVL", "TERM"}
    check(compose_env <= ALLOWED_ENV, f"env set by compose: {sorted(compose_env)}")

    secrets = {}
    for line in (ROOT / "secrets" / "host.env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            if len(v) >= 8 and k not in ALLOWED_SECRETS:
                secrets[k] = v
    key = ROOT / "secrets" / "approver" / "approver.key"
    if key.exists():
        body = "".join(key.read_text().split("\n")[1:-2])
        secrets["approver private key"] = body
    found = [name for name, value in secrets.items() if value and value in env]
    check(
        not found,
        f"no other secret in the responder env ({len(secrets)} values compared; allowed:"
        f" {', '.join(sorted(ALLOWED_SECRETS))})",
    )
    if found:
        print("      leaked:", ", ".join(found))
    print(f"\nresponder config/env: {sum(results)} passed, {len(results) - sum(results)} failed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
