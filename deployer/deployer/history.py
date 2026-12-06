"""Change history in SQLite on the deployer's own volume (survives Postgres problems)."""

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

_SCHEMA = """
create table if not exists changes (
    id            integer primary key autoincrement,
    kind          text not null,          -- deploy | config | scale
    service       text not null,
    from_version  text,
    to_version    text,
    replicas_from integer,
    replicas_to   integer,
    config_diff   text,                   -- json {key: {"old": ..., "new": ...}}, secrets masked
    migrations    text,                   -- json [applied migration ids]
    actor         text not null,
    message       text not null,
    status        text not null,          -- succeeded | failed
    health        text,                   -- health of the service after the change
    error         text,
    started_at    text not null,
    finished_at   text
)
"""

_SECRET_KEY = re.compile(r"PASSWORD|SECRET|TOKEN|KEY", re.I)
_URL_PASSWORD = re.compile(r"(://[^:/@]+:)[^@]+@")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def mask(key: str, value: str | None) -> str | None:
    if value is None:
        return None
    if _SECRET_KEY.search(key):
        return "***"
    return _URL_PASSWORD.sub(r"\1***@", value)


def parse_since(since: str | None) -> str | None:
    """ISO timestamp, or a relative window like 30m / 2h / 1d."""
    if not since:
        return None
    m = re.fullmatch(r"(\d+)([smhd])", since)
    if m:
        unit = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[m[2]]
        return (datetime.now(UTC) - timedelta(**{unit: int(m[1])})).isoformat(timespec="seconds")
    dt = datetime.fromisoformat(since)
    return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).isoformat(timespec="seconds")


class History:
    def __init__(self, data_dir: str) -> None:
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(Path(data_dir) / "history.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute(_SCHEMA)
        self.db.commit()

    def start(self, kind: str, service: str, actor: str, message: str, **fields) -> int:
        cols = {"kind": kind, "service": service, "actor": actor, "message": message}
        cols |= {"status": "running", "started_at": now()}
        cols |= {k: json.dumps(v) if isinstance(v, dict | list) else v for k, v in fields.items()}
        cur = self.db.execute(
            f"insert into changes ({', '.join(cols)}) values ({', '.join('?' * len(cols))})",
            list(cols.values()),
        )
        self.db.commit()
        return cur.lastrowid

    def finish(self, change_id: int, status: str, **fields) -> dict:
        cols = {"status": status, "finished_at": now()}
        cols |= {k: json.dumps(v) if isinstance(v, dict | list) else v for k, v in fields.items()}
        self.db.execute(
            f"update changes set {', '.join(f'{k} = ?' for k in cols)} where id = ?",
            [*cols.values(), change_id],
        )
        self.db.commit()
        return self.get(change_id)

    def get(self, change_id: int) -> dict:
        row = self.db.execute("select * from changes where id = ?", (change_id,)).fetchone()
        return _row(row)

    def list(self, service: str | None, since: str | None) -> list[dict]:
        sql, args = "select * from changes where 1 = 1", []
        if service:
            sql, args = sql + " and service = ?", [*args, service]
        if since:
            sql, args = sql + " and started_at >= ?", [*args, since]
        return [_row(r) for r in self.db.execute(sql + " order by id desc", args)]


def _row(row: sqlite3.Row) -> dict:
    out = dict(row)
    for key in ("config_diff", "migrations"):
        if out.get(key):
            out[key] = json.loads(out[key])
    out["time"] = out["started_at"]
    return out
