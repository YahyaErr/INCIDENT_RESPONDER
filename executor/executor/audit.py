"""Append-only audit log: SQLite on the executor's volume, hash-chained, also printed to stdout.

hash = sha256(prev_hash + canonical(row without prev_hash and hash)); the first prev_hash is 64
zeros. Triggers abort any UPDATE or DELETE. Every row is also logged as one JSON line (with its
hash), so Loki keeps an outside copy: that also catches the newest rows being cut off the file,
which the chain alone cannot show.

Decisions: refused (any gate step said no), approved (token accepted, jti used up), executed,
failed (the action ran and did not succeed), dry_run (checks 4-6 passed, nothing changed).
"""

import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from executor.canonical import canonical, sha256_hex

GENESIS = "0" * 64
COLUMNS = (
    "id",
    "ts",
    "incident_id",
    "action",
    "params_json",
    "responder_id",
    "approver",
    "jti",
    "decision",
    "reason",
    "result",
    "before_json",
    "after_json",
    "prev_hash",
    "hash",
)
CHANGES = ("executed", "failed")  # rows that count for rate limits

SCHEMA = """
create table if not exists audit (
    id           integer primary key,
    ts           text not null,
    incident_id  text,
    action       text not null,
    params_json  text not null,
    responder_id text,
    approver     text,
    jti          text,
    decision     text not null check (decision in
                     ('refused', 'approved', 'executed', 'failed', 'dry_run')),
    reason       text,
    result       text,
    before_json  text,
    after_json   text,
    prev_hash    text not null,
    hash         text not null
);
-- One approval per token: the jti is used up in the same transaction as the approved row.
create unique index if not exists audit_jti_once on audit (jti) where decision = 'approved';
create index if not exists audit_incident on audit (incident_id);
create index if not exists audit_action_ts on audit (action, ts);
create trigger if not exists audit_no_update before update on audit
begin select raise(abort, 'audit log is append-only'); end;
create trigger if not exists audit_no_delete before delete on audit
begin select raise(abort, 'audit log is append-only'); end;
"""


class Replay(Exception):
    """The token's jti was already used (HTTP 409)."""


def row_hash(prev_hash: str, row: dict) -> str:
    body = {k: row[k] for k in COLUMNS if k not in ("prev_hash", "hash")}
    return sha256_hex(prev_hash + canonical(body))


def _json(value: Any) -> str | None:
    return None if value is None else canonical(value)


class AuditLog:
    def __init__(self, path: str | Path, emit=None, clock=time.time) -> None:
        """emit(row): called after each committed append (stdout JSON line in the service)."""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        # Autocommit mode; transactions are explicit (BEGIN IMMEDIATE takes the write lock).
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("pragma synchronous=full")
        self.db.executescript(SCHEMA)
        self.emit = emit
        self.clock = clock

    def close(self) -> None:
        self.db.close()

    def append(
        self,
        *,
        action: str,
        decision: str,
        params: Any,
        incident_id: Any = None,
        responder_id: str | None = None,
        approver: str | None = None,
        jti: str | None = None,
        reason: str | None = None,
        result: Any = None,
        before: Any = None,
        after: Any = None,
    ) -> dict:
        """Append one row in its own write transaction. For decision 'approved' a jti that was
        already approved raises Replay and nothing is written."""
        self.db.execute("begin immediate")
        try:
            last = self.db.execute("select id, hash from audit order by id desc limit 1").fetchone()
            row = {
                "id": (last["id"] + 1) if last else 1,
                "ts": datetime.fromtimestamp(self.clock(), UTC).isoformat(timespec="milliseconds"),
                "incident_id": None if incident_id is None else str(incident_id)[:64],
                "action": action,
                "params_json": params if isinstance(params, str) else canonical(params),
                "responder_id": responder_id,
                "approver": approver,
                "jti": jti,
                "decision": decision,
                "reason": reason,
                "result": _json(result),
                "before_json": _json(before),
                "after_json": _json(after),
                "prev_hash": last["hash"] if last else GENESIS,
            }
            row["hash"] = row_hash(row["prev_hash"], row)
            try:
                self.db.execute(
                    f"insert into audit ({', '.join(COLUMNS)})"
                    f" values ({', '.join('?' for _ in COLUMNS)})",
                    [row[c] for c in COLUMNS],
                )
            except sqlite3.IntegrityError as exc:
                if decision == "approved" and "audit.jti" in str(exc):
                    raise Replay(jti) from exc
                raise
            self.db.execute("commit")
        except BaseException:
            self.db.execute("rollback")
            raise
        if self.emit is not None:
            self.emit(row)
        return row

    def list(self, incident_id: str | None = None, limit: int = 200) -> list[dict]:
        if incident_id:
            cur = self.db.execute(
                "select * from audit where incident_id = ? order by id desc limit ?",
                (incident_id, limit),
            )
        else:
            cur = self.db.execute("select * from audit order by id desc limit ?", (limit,))
        return [dict(r) for r in cur]

    def count_changes(self, action: str | None, since_ts: float, target=None) -> int:
        """Executed/failed rows since `since_ts` (epoch seconds), optionally for one action and
        for rows whose target(params) equals `target`."""
        since = datetime.fromtimestamp(since_ts, UTC).isoformat(timespec="milliseconds")
        sql = "select action, params_json from audit where decision in (?, ?) and ts >= ?"
        args: list = [*CHANGES, since]
        if action is not None:
            sql += " and action = ?"
            args.append(action)
        rows = self.db.execute(sql, args).fetchall()
        if target is None:
            return len(rows)
        key, want = target
        return sum(1 for r in rows if key(r["action"], r["params_json"]) == want)

    def verify(self) -> dict:
        """Recompute the whole chain."""
        prev, n, expected_id = GENESIS, 0, 1
        for r in self.db.execute("select * from audit order by id"):
            row = dict(r)
            problem = None
            if row["id"] != expected_id:
                problem = f"id {row['id']} where {expected_id} was expected (rows missing)"
            elif row["prev_hash"] != prev:
                problem = "prev_hash does not match the previous row's hash"
            elif row_hash(prev, row) != row["hash"]:
                problem = "hash does not match the row's content"
            if problem:
                return {"valid": False, "rows": n, "first_bad_id": row["id"], "problem": problem}
            prev, n, expected_id = row["hash"], n + 1, expected_id + 1
        return {"valid": True, "rows": n, "head_hash": prev}
