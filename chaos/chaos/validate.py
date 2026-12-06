"""Validate every scenario file: schema, unique ids, file names, alert and flag names.

uv run --package chaos python -m chaos.validate
"""

import sys
from pathlib import Path

import yaml
from pydantic import ValidationError

from chaos.schema import Ramp, Scenario, SetFaultFlag, load

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = ROOT / "chaos" / "scenarios"
ALERTS = ROOT / "infra" / "prometheus" / "rules" / "alerts.yml"

# Fault flags each service registers on its control port (services/common/common/*.py and the
# services' own modules).
FAULT_FLAGS = {
    "common": {"block_event_loop", "leak_conn_on_error"},
    "inventory": {"leak_memory"},
    "notifier": {"stuck_consumer", "poison_job_crash"},
}


def alert_names() -> set[str]:
    groups = yaml.safe_load(ALERTS.read_text())["groups"]
    return {rule["alert"] for group in groups for rule in group["rules"] if "alert" in rule}


def check(scenario: Scenario, path: Path, alerts: set[str]) -> list[str]:
    errors = []
    if not path.name.startswith(f"{scenario.id}-"):
        errors.append(f"file name must start with '{scenario.id}-'")
    for expected in scenario.expected_alerts:
        if expected.name not in alerts:
            errors.append(f"unknown alert {expected.name!r} (not in {ALERTS.name})")
    for step in scenario.inject:
        if isinstance(step, SetFaultFlag | Ramp) and step.flag:
            known = FAULT_FLAGS["common"] | FAULT_FLAGS.get(step.service or "", set())
            if step.flag not in known:
                errors.append(f"{step.service} has no fault flag {step.flag!r}")
    return errors


def main() -> int:
    alerts = alert_names()
    files = sorted(SCENARIOS.glob("*.yaml"))
    seen: dict[str, str] = {}
    failed = 0
    for path in files:
        try:
            scenario = load(path)
        except (ValidationError, yaml.YAMLError) as exc:
            print(f"FAIL {path.name}: {exc}")
            failed += 1
            continue
        errors = check(scenario, path, alerts)
        if scenario.id in seen:
            errors.append(f"duplicate id (also in {seen[scenario.id]})")
        seen[scenario.id] = path.name
        for err in errors:
            print(f"FAIL {path.name}: {err}")
        failed += bool(errors)
    print(f"scenarios: {len(files)} files, {failed} invalid")
    return 1 if failed or not files else 0


if __name__ == "__main__":
    sys.exit(main())
