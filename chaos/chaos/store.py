"""The injector's own SQLite store (volume chaos_data): runs with a frozen copy of the scenario
(ground truth included) and the baseline environment of each service."""

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, data_dir: str) -> None:
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(Path(data_dir) / "chaos.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            create table if not exists runs (
                id             text primary key,
                scenario_id    text not null,
                status         text not null,  -- injecting, active, failed, interrupted, reset
                created_at     text not null,
                incident_start text,
                injected_at    text,
                ended_at       text,
                error          text,
                scenario       text not null,  -- JSON snapshot, ground truth included
                log            text not null default '[]'
            );
            create table if not exists baseline (
                service     text primary key,
                env         text not null,     -- JSON list, as Docker reports Config.Env
                captured_at text not null
            );
            """
        )
        # A restart of the injector loses its background tasks (ramps, re-applies).
        self.db.execute(
            "update runs set status = 'interrupted', ended_at = ? where status in"
            " ('injecting', 'active')",
            (now(),),
        )
        self.db.commit()

    def create_run(self, scenario_id: str, scenario: dict) -> str:
        run_id = uuid.uuid4().hex[:12]
        self.db.execute(
            "insert into runs (id, scenario_id, status, created_at, scenario)"
            " values (?, ?, 'injecting', ?, ?)",
            (run_id, scenario_id, now(), json.dumps(scenario)),
        )
        self.db.commit()
        return run_id

    def update_run(self, run_id: str, **fields) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.db.execute(f"update runs set {cols} where id = ?", (*fields.values(), run_id))
        self.db.commit()

    def log(self, run_id: str, message: str) -> None:
        row = self.db.execute("select log from runs where id = ?", (run_id,)).fetchone()
        entries = json.loads(row["log"]) + [{"time": now(), "message": message}]
        self.update_run(run_id, log=json.dumps(entries))

    def get_run(self, run_id: str) -> dict | None:
        row = self.db.execute("select * from runs where id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["scenario"] = json.loads(out["scenario"])
        out["log"] = json.loads(out["log"])
        return out

    def open_runs(self) -> list[str]:
        rows = self.db.execute("select id from runs where status in ('injecting', 'active')")
        return [r["id"] for r in rows]

    def set_baseline(self, service: str, env: list[str]) -> None:
        self.db.execute(
            "insert into baseline (service, env, captured_at) values (?, ?, ?)"
            " on conflict (service) do update set env = excluded.env,"
            " captured_at = excluded.captured_at",
            (service, json.dumps(sorted(env)), now()),
        )
        self.db.commit()

    def baseline(self, service: str) -> list[str] | None:
        row = self.db.execute("select env from baseline where service = ?", (service,)).fetchone()
        return json.loads(row["env"]) if row else None
