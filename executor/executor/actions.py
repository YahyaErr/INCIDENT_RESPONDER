"""The six actions: policy checks (gate step 4), lock/rate keys (step 5), live preconditions
(step 6, run while holding the lock) and execution.

Refusals raise Refuse(status, reason). Execution returns an Outcome; it never raises for an
action that ran and failed (that is decision "failed", recorded with what was seen).
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from executor import models as m
from executor.clients import Deployer, DockerExec, Postgres, container_env, container_view
from executor.policy import Catalog, PgTerminate, check_config_value

ACTOR = "executor"


class Refuse(Exception):
    def __init__(self, status: int, reason: str, detail: Any = None) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.detail = detail


@dataclass
class Plan:
    """What step 6 found: shown by dry runs, used by execution."""

    checks: dict = field(default_factory=dict)
    data: dict = field(default_factory=dict)


@dataclass
class Outcome:
    ok: bool
    result: dict
    before: Any = None
    after: Any = None


def _version(tag: str) -> tuple[int, ...]:
    return tuple(int(x) for x in tag.split("."))


def _tag_of(image: str) -> str:
    return image.rsplit(":", 1)[-1]


# ---------------------------------------------------------------- step 4: policy (static) -----


def policy_check(action: str, body: m.Body, cat: Catalog) -> None:
    p = cat.policy
    service = getattr(body, "service", None)
    if service is not None:
        if service in p.never_touch:
            raise Refuse(422, f"{service} is never changed by the executor")
        if service not in p.services:
            raise Refuse(422, f"unknown service {service!r}")
        if not cat.allowed(service, action):
            raise Refuse(422, f"{action} is not allowed for {service}")
    if isinstance(body, m.Scale):
        if not p.replicas.min <= body.replicas <= p.replicas.max:
            raise Refuse(422, f"replicas must be {p.replicas.min}..{p.replicas.max}")
    elif isinstance(body, m.SetConfig):
        rule = p.config_keys.get(body.key)
        if rule is None:
            raise Refuse(422, f"config key {body.key!r} may not be changed")
        if body.service not in rule.services:
            raise Refuse(422, f"config key {body.key} may not be changed on {body.service}")
        try:
            check_config_value(rule, body.value)
        except ValueError as exc:
            raise Refuse(422, f"{body.key}: {exc}") from exc
    elif isinstance(body, m.PgTerminate):
        pol = p.pg_terminate
        if body.filter is not None:
            f = body.filter
            if f.state not in pol.allowed_states:
                raise Refuse(422, f"state must be one of {pol.allowed_states}")
            if f.min_age_seconds < pol.min_age_seconds:
                raise Refuse(422, f"min_age_seconds must be at least {pol.min_age_seconds}")
            if f.max_count > pol.max_count:
                raise Refuse(422, f"max_count must be at most {pol.max_count}")
            app = f.application_name
        else:
            app = body.expected_application_name
        if protected_app(app, pol):
            raise Refuse(422, f"sessions of {app!r} are protected")


def protected_app(app: str, pol: PgTerminate) -> bool:
    return app in pol.protected_application_names or app.startswith(
        tuple(pol.protected_application_prefixes)
    )


# ---------------------------------------------------------------- step 5: keys ----------------


def lock_key(action: str, body: m.Body, cat: Catalog) -> str:
    """One action at a time per target. Sessions of an application share the service's key
    (application_name = service name), so 'roll back orders' and 'terminate orders sessions'
    never overlap; a flag shares its owner service's key."""
    if isinstance(body, m.ToggleFlag):
        return cat.flag_owner.get(body.flag, f"flag:{body.flag}")
    if isinstance(body, m.PgTerminate):
        return body.filter.application_name if body.filter else body.expected_application_name
    return body.service


def rate_target(action: str, params: dict | str) -> str | None:
    """Target an audit row counts against (per-target rate limits)."""
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            return None
    if not isinstance(params, dict):
        return None
    if action == "toggle_flag":
        return params.get("flag")
    return params.get("service")


# ---------------------------------------------------------------- pg_terminate helpers --------

SESSIONS_SQL = """
select a.pid, a.usename, coalesce(a.application_name, '') as application_name, a.state,
       a.backend_type, a.backend_start, a.xact_start, a.state_change,
       coalesce(r.rolsuper, false) as rolsuper,
       extract(epoch from now() - a.state_change)::float8 as state_age_seconds
from pg_stat_activity a left join pg_roles r on r.oid = a.usesysid
where a.pid <> pg_backend_pid()
"""


def protection(row: dict, pol: PgTerminate) -> str | None:
    """Why a session must not be terminated, or None."""
    if row.get("backend_type") != "client backend":
        return "not a client backend"
    if row.get("rolsuper"):
        return "superuser session"
    role = row.get("usename") or ""
    if not role:
        return "no role"
    if role in pol.protected_roles or role.startswith(tuple(pol.protected_role_prefixes)):
        return f"protected role {role}"
    if protected_app(row.get("application_name") or "", pol):
        return f"protected application {row.get('application_name')}"
    if role not in pol.allowed_roles:
        return f"role {role} is not allowed"
    return None


def select_sessions(rows: list[dict], f: m.TerminateFilter, pol: PgTerminate) -> dict:
    """Filter mode: matching unprotected sessions, oldest in their state first, capped."""
    matching, protected = [], []
    for row in rows:
        if row.get("application_name") != f.application_name or row.get("state") != f.state:
            continue
        if (row.get("state_age_seconds") or 0) < f.min_age_seconds:
            continue
        why = protection(row, pol)
        if why:
            protected.append({"pid": row["pid"], "reason": why})
        else:
            matching.append(row)
    matching.sort(key=lambda r: r["state_change"] or r["backend_start"])
    cap = min(f.max_count, pol.max_count)
    return {"targets": matching[:cap], "over_cap": matching[cap:], "protected": protected}


def same_start(expected: str, actual: datetime) -> bool:
    """expected_backend_start matches; to the second if it was given without fractions (the
    inspector shows seconds), exactly otherwise."""
    want = datetime.fromisoformat(expected)
    if want.microsecond == 0:
        return want == actual.replace(microsecond=0)
    return want == actual


def session_view(row: dict) -> dict:
    return {
        "pid": row["pid"],
        "role": row.get("usename"),
        "application_name": row.get("application_name"),
        "state": row.get("state"),
        "backend_start": row["backend_start"].isoformat() if row.get("backend_start") else None,
        "state_age_seconds": round(row.get("state_age_seconds") or 0, 1),
    }


# ---------------------------------------------------------------- live checks and execution ---


class Actions:
    def __init__(self, cat: Catalog, docker: DockerExec, deployer: Deployer, pg: Postgres):
        self.cat = cat
        self.docker = docker
        self.deployer = deployer
        self.pg = pg

    async def check(self, action: str, body: m.Body) -> Plan:
        """Step 6: live preconditions, run while holding the target's lock."""
        return await getattr(self, f"_check_{action}")(body)

    async def run(self, action: str, body: m.Body, plan: Plan, approver: str) -> Outcome:
        return await getattr(self, f"_run_{action}")(body, plan, approver)

    def _message(self, body: m.Body, what: str, approver: str) -> str:
        return f"incident {body.incident_id}: {what} (approved by {approver}, via executor)"

    async def _containers(self, service: str) -> list[dict]:
        found = await self.docker.containers(service)
        if not found:
            raise Refuse(409, f"{service} has no containers")
        return found

    # -- pool budget: sum over DB services of replicas x DB_POOL_MAX ----------------------------

    async def pool_usage(self) -> dict:
        usage = {}
        for service in self.cat.db_services():
            found = await self.docker.containers(service)
            env = container_env(await self.docker.inspect(found[0]["name"])) if found else {}
            fallback = self.cat.db_pool_max[service]
            usage[service] = {
                "replicas": len(found),
                "db_pool_max": int(env.get("DB_POOL_MAX", fallback)),
                "db_pool_min": int(env.get("DB_POOL_MIN", 0)),
            }
        return usage

    def _budget(self, usage: dict, service: str, replicas=None, pool_max=None) -> dict:
        def total(u):
            return sum(v["replicas"] * v["db_pool_max"] for v in u.values())

        new = {k: dict(v) for k, v in usage.items()}
        if replicas is not None:
            new[service]["replicas"] = replicas
        if pool_max is not None:
            new[service]["db_pool_max"] = pool_max
        current, after = total(usage), total(new)
        check = {"budget": self.cat.pool_budget, "current_total": current, "new_total": after}
        # A change that lowers the total is always allowed (it is the way back under budget).
        if after > self.cat.pool_budget and after > current:
            raise Refuse(
                409,
                f"DB pool budget: replicas x DB_POOL_MAX would be {after} connections, "
                f"budget {self.cat.pool_budget} (now {current})",
                check,
            )
        return check

    # -- restart ---------------------------------------------------------------------------------

    async def _check_restart(self, body: m.Restart) -> Plan:
        found = await self._containers(body.service)
        return Plan(
            checks={
                "containers": [
                    {"name": c["name"], "state": c["State"], "status": c["Status"]} for c in found
                ]
            },
            data={"names": [c["name"] for c in found]},
        )

    async def _run_restart(self, body: m.Restart, plan: Plan, approver: str) -> Outcome:
        timeout = self.cat.policy.health_wait_seconds
        before, steps, ok = [], [], True
        for name in plan.data["names"]:
            info = await self.docker.inspect(name)
            before.append(container_view(info))
            if info["State"]["Running"]:
                await self.docker.restart(name)
                op = "restart"
            else:
                await self.docker.start(name)
                op = "start"
            health = await self.docker.wait_healthy(name, timeout)
            steps.append({"container": name, "op": op, "health": health})
            if health != "healthy":
                ok = False
                break
        after = [container_view(await self.docker.inspect(n)) for n in plan.data["names"]]
        return Outcome(ok, {"steps": steps, "health_wait_seconds": timeout}, before, after)

    # -- rollback --------------------------------------------------------------------------------

    async def _check_rollback(self, body: m.Rollback) -> Plan:
        found = await self._containers(body.service)
        current = _tag_of(found[0]["Image"])
        checks: dict = {"current": current, "target": body.tag}
        tags = await self.deployer.images(body.service)
        if body.tag not in tags:
            raise Refuse(409, f"tag {body.tag} is not available for {body.service}", checks)
        if _version(body.tag) >= _version(current):
            raise Refuse(409, f"not a rollback: {body.tag} is not older than {current}", checks)
        history = await self.deployer.deploys(body.service)
        seen = [
            c
            for c in history
            if c.get("kind") == "deploy"
            and c.get("status") == "succeeded"
            and body.tag in (c.get("from_version"), c.get("to_version"))
        ]
        if not seen:
            raise Refuse(409, f"{body.service} {body.tag} was never deployed before", checks)
        checks["previously_deployed"] = seen[0]["time"]
        migrations = await self.deployer.migrations(body.service, current, body.tag)
        checks["migrations_between"] = [x["version"] for x in migrations]
        if migrations:
            raise Refuse(
                409,
                f"requires escalation: release migrations between {body.tag} and {current} "
                f"({', '.join(checks['migrations_between'])}); a rollback does not undo them",
                checks,
            )
        return Plan(checks=checks, data={"current": current})

    async def _run_rollback(self, body: m.Rollback, plan: Plan, approver: str) -> Outcome:
        current = plan.data["current"]
        msg = self._message(body, f"roll back {body.service} {current} -> {body.tag}", approver)
        status, data = await self.deployer.write(
            "/deploy", {"service": body.service, "tag": body.tag, "actor": ACTOR, "message": msg}
        )
        return await self._deployer_outcome(body.service, status, data, {"image_tag": current})

    async def _deployer_outcome(self, service: str, status: int, data: dict, before) -> Outcome:
        ok = status == 200 and data.get("status") == "succeeded" and data.get("health") == "healthy"
        found = await self.docker.containers(service)
        after = {
            "replicas": len(found),
            "image_tags": sorted({_tag_of(c["Image"]) for c in found}),
            "states": [c["State"] for c in found],
        }
        keep = ("id", "kind", "status", "health", "from_version", "to_version", "migrations")
        result = {"deployer_status": status, "change": {k: data.get(k) for k in keep}}
        if status != 200:
            result["error"] = data.get("detail", data)
        return Outcome(ok, result, before, after)

    # -- scale -----------------------------------------------------------------------------------

    async def _check_scale(self, body: m.Scale) -> Plan:
        found = await self._containers(body.service)
        checks: dict = {"replicas_now": len(found), "replicas_new": body.replicas}
        if body.service in self.cat.db_pool_max and self.cat.db_pool_max[body.service]:
            usage = await self.pool_usage()
            checks["pool"] = self._budget(usage, body.service, replicas=body.replicas)
        return Plan(checks=checks, data={"replicas_now": len(found)})

    async def _run_scale(self, body: m.Scale, plan: Plan, approver: str) -> Outcome:
        msg = self._message(
            body, f"scale {body.service} {plan.data['replicas_now']} -> {body.replicas}", approver
        )
        status, data = await self.deployer.write(
            "/scale",
            {"service": body.service, "replicas": body.replicas, "actor": ACTOR, "message": msg},
        )
        before = {"replicas": plan.data["replicas_now"]}
        out = await self._deployer_outcome(body.service, status, data, before)
        out.ok = out.ok and out.after["replicas"] == body.replicas
        return out

    # -- set_config ------------------------------------------------------------------------------

    async def _check_set_config(self, body: m.SetConfig) -> Plan:
        found = await self._containers(body.service)
        rule = self.cat.policy.config_keys[body.key]
        value = check_config_value(rule, body.value)
        env = container_env(await self.docker.inspect(found[0]["name"]))
        checks: dict = {"current": env.get(body.key), "new": value}
        if body.key in ("DB_POOL_MAX", "DB_POOL_MIN"):
            usage = await self.pool_usage()
            live = usage[body.service]
            if body.key == "DB_POOL_MAX":
                if int(value) < live["db_pool_min"]:
                    raise Refuse(
                        409,
                        f"DB_POOL_MAX {value} is below DB_POOL_MIN {live['db_pool_min']}: "
                        "lower DB_POOL_MIN first",
                        checks,
                    )
                checks["pool"] = self._budget(usage, body.service, pool_max=int(value))
            elif int(value) > live["db_pool_max"]:
                raise Refuse(
                    409, f"DB_POOL_MIN {value} is above DB_POOL_MAX {live['db_pool_max']}", checks
                )
        return Plan(checks=checks, data={"value": value, "before": env.get(body.key)})

    async def _run_set_config(self, body: m.SetConfig, plan: Plan, approver: str) -> Outcome:
        value = plan.data["value"]
        msg = self._message(body, f"set {body.key} on {body.service}", approver)
        status, data = await self.deployer.write(
            "/config",
            {
                "service": body.service,
                "key": body.key,
                "value": value,
                "actor": ACTOR,
                "message": msg,
            },
        )
        out = await self._deployer_outcome(
            body.service, status, data, {body.key: plan.data["before"]}
        )
        found = await self.docker.containers(body.service)
        if found:
            now = container_env(await self.docker.inspect(found[0]["name"])).get(body.key)
            out.after[body.key] = now
            out.ok = out.ok and now == value
        return out

    # -- toggle_flag -----------------------------------------------------------------------------

    async def _check_toggle_flag(self, body: m.ToggleFlag) -> Plan:
        owner = self.cat.flag_owner.get(body.flag)
        if owner is None:
            raise Refuse(409, f"flag {body.flag!r} is not in the catalog")
        async with self.pg.connect("flag") as conn:
            current = await conn.fetchval(
                "select enabled from feature_flags where name = $1", body.flag
            )
        if current is None:
            raise Refuse(409, f"flag {body.flag!r} does not exist in the database")
        checks = {"owner": owner, "current": current, "new": body.enabled}
        return Plan(checks=checks, data={"current": current})

    async def _run_toggle_flag(self, body: m.ToggleFlag, plan: Plan, approver: str) -> Outcome:
        async with self.pg.connect("flag") as conn:
            async with conn.transaction():
                # The audit trigger records app.actor in feature_flag_changes.
                await conn.execute("select set_config('app.actor', $1, true)", ACTOR)
                row = await conn.fetchrow(
                    "update feature_flags set enabled = $2 where name = $1"
                    " returning enabled, updated_at",
                    body.flag,
                    body.enabled,
                )
        ok = row is not None and row["enabled"] == body.enabled
        after = {"enabled": row["enabled"] if row else None}
        result = {"changed": plan.data["current"] != body.enabled}
        return Outcome(ok, result, {"enabled": plan.data["current"]}, after)

    # -- pg_terminate ----------------------------------------------------------------------------

    async def _sessions(self, conn, where: str = "", *args) -> list[dict]:
        return [dict(r) for r in await conn.fetch(SESSIONS_SQL + where, *args)]

    async def _check_pg_terminate(self, body: m.PgTerminate) -> Plan:
        pol = self.cat.policy.pg_terminate
        async with self.pg.connect("signal") as conn:
            if body.filter is not None:
                f = body.filter
                rows = await self._sessions(
                    conn,
                    " and a.application_name = $1 and a.state = $2",
                    f.application_name,
                    f.state,
                )
                picked = select_sessions(rows, f, pol)
                targets = picked["targets"]
                checks = {
                    "mode": "filter",
                    "would_terminate": [session_view(r) for r in targets],
                    "matching_over_cap": len(picked["over_cap"]),
                    "protected_skipped": picked["protected"],
                }
            else:
                rows = await self._sessions(conn, " and a.pid = $1", body.pid)
                if not rows:
                    raise Refuse(409, f"session {body.pid} no longer exists")
                row = rows[0]
                if row["application_name"] != body.expected_application_name:
                    raise Refuse(
                        409,
                        f"session {body.pid} now belongs to {row['application_name']!r}, "
                        f"not {body.expected_application_name!r}",
                    )
                if not row["backend_start"] or not same_start(
                    body.expected_backend_start, row["backend_start"]
                ):
                    raise Refuse(409, f"session {body.pid} is a different session (pid reused)")
                why = protection(row, pol)
                if why:
                    raise Refuse(409, f"session {body.pid} is protected: {why}")
                targets = [row]
                checks = {"mode": "pid", "would_terminate": [session_view(row)]}
        return Plan(checks=checks, data={"targets": targets})

    async def _run_pg_terminate(self, body: m.PgTerminate, plan: Plan, approver: str) -> Outcome:
        targets = plan.data["targets"]
        terminated, skipped = [], []
        async with self.pg.connect("signal") as conn:
            for row in targets:
                # Same pid AND same backend_start in one statement: a reused pid is never hit.
                done = await conn.fetchval(
                    "select pg_terminate_backend(pid, 5000) from pg_stat_activity"
                    " where pid = $1 and backend_start = $2 and application_name = $3",
                    row["pid"],
                    row["backend_start"],
                    row["application_name"],
                )
                (terminated if done else skipped).append(row["pid"])
            pids = [r["pid"] for r in targets]
            remaining = await self._sessions(conn, " and a.pid = any($1::int[])", pids)
        result = {"terminated": terminated, "not_terminated": skipped}
        before = [session_view(r) for r in targets]
        after = {"still_present": [session_view(r) for r in remaining]}
        return Outcome(not skipped and not remaining, result, before, after)
