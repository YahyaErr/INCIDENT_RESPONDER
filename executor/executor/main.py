"""Action executor: the only way the responder changes anything, one approved action at a time.

POST /actions/{restart|rollback|scale|set_config|toggle_flag|pg_terminate}[?dry_run=true]
     body: {"incident_id": ..., <action params>}
     real calls: Authorization: Bearer <approval token>, X-Responder-Id: <id>
GET  /audit?incident_id=&limit=      audit rows, newest first
GET  /audit/verify                   recompute the hash chain

The gate, in this order (every attempt is audited, allowed or refused):
  1. token signature (Ed25519/EdDSA) valid, not expired, claims well-formed     -> 401
  2. sha256(canonical {action, params, incident_id}) == token params_hash      -> 403
  3. jti unused; used up in the same DB transaction as the "approved" row      -> 409
  4. request model (extra fields rejected) + catalog/policy.yaml               -> 422
  5. rate limits from the audit log -> 429; per-target lock (non-blocking)     -> 423
  6. live preconditions, holding the lock                                      -> 409
  then the action runs: decision executed (200) or failed (502).
?dry_run=true runs 4-6 without a token and changes nothing (decision dry_run).

Single process, single replica: the per-target locks live in memory.
"""

import hmac
import json
import re
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Header, Query, Request
from fastapi.responses import JSONResponse
from prometheus_client import Counter
from pydantic import ValidationError

from common.app import create_app
from common.config import BaseServiceSettings
from common.logging import get_logger
from executor import policy as pol
from executor.actions import Actions, Refuse, lock_key, policy_check, rate_target
from executor.audit import AuditLog, Replay
from executor.canonical import canonical, params_hash, split_body
from executor.clients import Deployer, DockerExec, Postgres
from executor.models import MODELS
from executor.tokens import PublicKey, TokenError, verify


class Settings(BaseServiceSettings):
    docker_url: str = "http://socket-proxy-exec:2375"
    deployer_url: str = "http://deployer:8000"
    deployer_write_token: str = ""
    compose_project: str = "incident-responder"
    signal_database_url: str = ""
    flag_database_url: str = ""
    approver_public_key: str = "/run/approver/approver.pub"
    catalog_dir: str = "/catalog"
    data_dir: str = "/data"


MAX_BODY = 4096
RESPONDER_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

settings = Settings()
log = get_logger("executor")
ACTIONS_TOTAL = Counter(
    "executor_actions_total",
    "Executor audit rows by action and decision (refused, approved, executed, failed, dry_run)",
    ["service", "action", "decision"],
)


def _emit(row: dict) -> None:
    action = row["action"] if row["action"] in MODELS else "unknown"
    ACTIONS_TOTAL.labels(settings.service_name, action, row["decision"]).inc()
    log.info(
        "audit %s %s incident=%s: %s",
        row["decision"],
        row["action"],
        row["incident_id"],
        row["reason"] or "",
        extra={"data": {"audit": row}},
    )


class KeyLocks:
    """Non-blocking per-target locks. No await between the test and the set, so no race."""

    def __init__(self) -> None:
        self.held: set[str] = set()

    def try_acquire(self, key: str) -> bool:
        if key in self.held:
            return False
        self.held.add(key)
        return True

    def release(self, key: str) -> None:
        self.held.discard(key)


def rate_check(action: str, params: dict, cat: pol.Catalog, audit: AuditLog, now: float) -> dict:
    """Step 5a: sliding windows over executed/failed rows. Raises Refuse(429)."""
    rl = cat.policy.rate_limits[action]
    if rl.per == "target":
        target = rate_target(action, params)
        n = audit.count_changes(action, now - rl.window_seconds, (rate_target, target))
        scope = f"{action} on {target}"
    else:
        n = audit.count_changes(action, now - rl.window_seconds)
        scope = action
    if n >= rl.max:
        raise Refuse(
            429, f"rate limit: {n} {scope} in the last {rl.window_seconds}s (max {rl.max})"
        )
    g = cat.policy.rate_limits["global"]
    total = audit.count_changes(None, now - g.window_seconds)
    if total >= g.max:
        raise Refuse(
            429, f"rate limit: {total} actions in the last {g.window_seconds}s (max {g.max})"
        )
    return {"recent": n, "max": rl.max, "global_recent": total, "global_max": g.max}


@asynccontextmanager
async def lifespan(app):
    cat = pol.load(settings.catalog_dir)  # an invalid policy stops the executor (fail closed)
    app.state.catalog = cat
    app.state.audit = AuditLog(f"{settings.data_dir}/audit.db", emit=_emit)
    app.state.key = PublicKey(settings.approver_public_key)
    app.state.locks = KeyLocks()
    docker = DockerExec(settings.docker_url, settings.compose_project)
    deployer = Deployer(settings.deployer_url, settings.deployer_write_token)
    pg = Postgres(settings.signal_database_url, settings.flag_database_url)
    app.state.actions = Actions(cat, docker, deployer, pg)
    yield
    await docker.aclose()
    await deployer.aclose()
    app.state.audit.close()


async def _audit_ready() -> None:
    app.state.audit.db.execute("select 1").fetchone()


async def _docker_ready() -> None:
    await app.state.actions.docker.ping()


app = create_app(
    settings, lifespan=lifespan, ready_checks={"audit": _audit_ready, "docker": _docker_ready}
)


def _reply(status: int, row: dict, **extra: Any) -> JSONResponse:
    body = {"decision": row["decision"], "reason": row["reason"], "audit_id": row["id"]}
    body.update({k: v for k, v in extra.items() if v is not None})
    return JSONResponse(body, status_code=status)


@app.post("/actions/{action}")
async def act(
    action: str,
    request: Request,
    dry_run: bool = False,
    authorization: str = Header(default=""),
    x_responder_id: str = Header(default=""),
):
    audit: AuditLog = app.state.audit
    cat: pol.Catalog = app.state.catalog
    raw = await request.body()
    body = None
    if len(raw) <= MAX_BODY:
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
    if isinstance(body, dict):
        incident_id, params = split_body(body)
        params_json = canonical(body)
    else:
        incident_id, params = None, None
        params_json = raw[:1000].decode(errors="replace")
    row_ctx: dict[str, Any] = {
        "action": action[:32],
        "params": params_json,
        "incident_id": incident_id if isinstance(incident_id, str) else None,
        "responder_id": x_responder_id[:64] or None,
    }

    def refuse(status: int, reason: str, detail: Any = None) -> JSONResponse:
        prefix = "dry run: " if dry_run else ""
        result = {"status": status} | ({"detail": detail} if detail is not None else {})
        row = audit.append(decision="refused", reason=prefix + reason, result=result, **row_ctx)
        return _reply(status, row, detail=detail)

    if action not in MODELS:
        return refuse(404, f"unknown action {action!r}; one of {sorted(MODELS)}")
    if len(raw) > MAX_BODY:
        return refuse(413, f"request body over {MAX_BODY} bytes")

    claims = None
    if not dry_run:
        # 1. token (and who is calling)
        token = authorization[7:] if authorization.startswith("Bearer ") else ""
        try:
            claims = verify(token.strip(), app.state.key.get())
        except TokenError as exc:
            return refuse(401, str(exc))
        if not RESPONDER_ID.match(x_responder_id):
            return refuse(401, "missing or invalid X-Responder-Id")
        row_ctx |= {"approver": claims.approver[:64], "jti": claims.jti}
        # 2. the token is for exactly this action, these params, this incident
        if params is None:
            return refuse(403, "body is not a JSON object, so it cannot match the token")
        want = params_hash(action, params, incident_id)
        if (
            claims.action != action
            or claims.incident_id != incident_id
            or not hmac.compare_digest(want, claims.params_hash)
        ):
            return refuse(403, "token does not match this action, params and incident_id")
        # 3. one use: the jti is used up together with the approved row
        try:
            audit.append(decision="approved", reason="token accepted", **row_ctx)
        except Replay:
            return refuse(409, "token already used (jti replay)")

    # 4. request model + policy
    if params is None:
        return refuse(422, "body must be a JSON object")
    try:
        model = MODELS[action].model_validate(body)
    except ValidationError as exc:
        errors = [
            {"loc": ".".join(str(x) for x in e["loc"]), "msg": e["msg"]} for e in exc.errors()
        ]
        return refuse(422, "invalid request", errors)
    try:
        policy_check(action, model, cat)
    except Refuse as r:
        return refuse(r.status, r.reason, r.detail)

    # 5. rate limit, then the per-target lock
    try:
        limits = rate_check(action, params, cat, audit, time.time())
    except Refuse as r:
        return refuse(r.status, r.reason)
    key = lock_key(action, model, cat)
    locks: KeyLocks = app.state.locks
    actions: Actions = app.state.actions

    if dry_run:
        if key in locks.held:
            return refuse(423, f"another action on {key} is in progress")
        try:
            plan = await actions.check(action, model)
        except Refuse as r:
            return refuse(r.status, r.reason, r.detail)
        except Exception as exc:
            log.error("dry run check %s failed: %r", action, exc, exc_info=exc)
            return refuse(503, f"precondition check failed: {exc!r}")
        hashed = params_hash(action, params, incident_id)
        row = audit.append(
            decision="dry_run",
            reason="checks 4-6 passed; nothing changed",
            result={"checks": plan.checks, "rate": limits},
            **row_ctx,
        )
        return _reply(
            200, row, checks=plan.checks, rate=limits, lock=key, params_hash=hashed, dry_run=True
        )

    if not locks.try_acquire(key):
        return refuse(423, f"another action on {key} is in progress")
    try:
        # 6. live preconditions, holding the lock
        try:
            plan = await actions.check(action, model)
        except Refuse as r:
            return refuse(r.status, r.reason, r.detail)
        except Exception as exc:
            log.error("check %s failed: %r", action, exc, exc_info=exc)
            return refuse(503, f"precondition check failed: {exc!r}")
        # run
        try:
            out = await actions.run(action, model, plan, claims.approver)
        except Exception as exc:
            log.error("%s failed: %r", action, exc, exc_info=exc)
            row = audit.append(
                decision="failed",
                reason=f"error while running: {exc!r}"[:500],
                result={"checks": plan.checks},
                **row_ctx,
            )
            return _reply(502, row, checks=plan.checks)
        row = audit.append(
            decision="executed" if out.ok else "failed",
            reason="done" if out.ok else "the action ran but the target is not in the wanted state",
            result=out.result | {"checks": plan.checks},
            before=out.before,
            after=out.after,
            **row_ctx,
        )
        return _reply(
            200 if out.ok else 502,
            row,
            checks=plan.checks,
            result=out.result,
            before=out.before,
            after=out.after,
        )
    finally:
        locks.release(key)


@app.get("/audit")
async def audit_rows(incident_id: str | None = None, limit: int = Query(200, ge=1, le=1000)):
    return {"rows": app.state.audit.list(incident_id, limit)}


@app.get("/audit/verify")
async def audit_verify():
    return app.state.audit.verify()
