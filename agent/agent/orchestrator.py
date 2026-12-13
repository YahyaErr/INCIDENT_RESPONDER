"""Runs incidents through the graph: alert intake and correlation, one incident at a time, the
approval pause, proposal timeouts, and resuming open incidents after a restart.

All graph runs go through one queue and one worker, so a thread never runs twice at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from langgraph.types import Command

from agent import metrics
from agent.alerts import Alert
from agent.store import Store
from common.logging import get_logger

log = get_logger("agent.orchestrator")


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class Settings:
    mode: str = "staged"
    approval_timeout_min: float = 15
    correlation_window_min: float = 15
    recursion_limit: int = 200


class DecisionError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Orchestrator:
    def __init__(
        self,
        store: Store,
        graph: Any,  # compiled LangGraph with a checkpointer
        settings: Settings,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.store = store
        self.graph = graph
        self.settings = settings
        self.clock = clock
        self.queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._intake = asyncio.Lock()

    def config(self, incident_id: str) -> dict[str, Any]:
        return {
            "configurable": {"thread_id": incident_id},
            "recursion_limit": self.settings.recursion_limit,
        }

    # --- alert intake -------------------------------------------------------------------------

    async def receive(self, alerts: list[Alert]) -> list[dict[str, Any]]:
        async with self._intake:
            results = [await self._receive_one(a) for a in alerts]
        await self.refresh_open()
        return results

    async def _receive_one(self, alert: Alert) -> dict[str, Any]:
        result = {"alertname": alert.name, "service": alert.service, "status": alert.status}
        known = await self.store.alert_incident(alert.fingerprint, alert.starts_at)
        if alert.status == "resolved":
            if not known:
                return {**result, "action": "ignored (no incident)"}
            resolved = await self.store.events(known, ["alert_resolved"])
            if any(e["payload"].get("fingerprint") == alert.fingerprint for e in resolved):
                return {**result, "action": "duplicate", "incident_id": known}
            await self.store.append(known, "alert_resolved", alert.record())
            return {**result, "action": "resolved", "incident_id": known}
        if known:
            return {**result, "action": "duplicate", "incident_id": known}

        window = timedelta(minutes=self.settings.correlation_window_min)
        incident_id = await self.store.correlated({alert.service}, self.clock() - window)
        if incident_id:
            await self.store.append(
                incident_id, "alert_received", {**alert.record(), "correlated": True}
            )
            incident = await self.store.incident(incident_id)
            if alert.opens_incident and incident and alert.started < incident["t0"]:
                await self.store.update_incident(incident_id, t0=alert.started)
            return {**result, "action": "attached", "incident_id": incident_id}
        if not alert.opens_incident:
            log.info("alert %s (%s) ignored: no open incident", alert.name, alert.service)
            return {**result, "action": "ignored (info, no incident)"}

        incident_id = await self._new_id(alert.started)
        active = await self.store.active_incidents()
        status = "queued" if active else "open"
        await self.store.create_incident(incident_id, self.settings.mode, alert.started, status)
        await self.store.append(incident_id, "alert_received", alert.record())
        if active:
            await self.store.append(incident_id, "incident_queued", {"behind": active[0]["id"]})
            log.info("incident %s queued behind %s", incident_id, active[0]["id"])
            return {**result, "action": "queued", "incident_id": incident_id}
        await self._start(incident_id)
        return {**result, "action": "opened", "incident_id": incident_id}

    async def _new_id(self, started: datetime) -> str:
        base = f"inc-{started.astimezone(UTC):%Y%m%d-%H%M%S}"
        candidate, n = base, 1
        while await self.store.incident(candidate):
            n += 1
            candidate = f"{base}-{n}"
        return candidate

    async def initial_state(self, incident_id: str) -> dict[str, Any]:
        alerts = [e["payload"] for e in await self.store.events(incident_id, ["alert_received"])]
        return {
            "incident_id": incident_id,
            "mode": self.settings.mode,
            "alerts": alerts,
            "evidence": {},
            "confirm_rounds": 0,
            "guard_retries": 0,
            "fix_attempts": 0,
            "steps": 0,
            "llm_tokens": 0,
        }

    async def _start(self, incident_id: str) -> None:
        await self.store.update_incident(incident_id, status="open")
        await self.store.append(incident_id, "incident_started", {"mode": self.settings.mode})
        log.info("incident %s started (%s)", incident_id, self.settings.mode)
        await self.queue.put((incident_id, await self.initial_state(incident_id)))

    async def start_next(self) -> str | None:
        if await self.store.active_incidents():
            return None
        nxt = await self.store.next_queued()
        if not nxt:
            return None
        await self._start(nxt["id"])
        return nxt["id"]

    # --- running ------------------------------------------------------------------------------

    async def run(self, incident_id: str, graph_input: Any) -> None:
        try:
            result = await self.graph.ainvoke(graph_input, self.config(incident_id))
        except Exception as exc:  # a bug, ops-db down, ...: keep the incident open for a human
            log.exception("incident %s: graph run failed", incident_id)
            await self.store.append(incident_id, "error", {"error": repr(exc)[:500]})
            return
        if result.get("__interrupt__"):
            log.info("incident %s waiting for approval", incident_id)
            return
        await self._close(incident_id, result)
        await self.start_next()

    async def _close(self, incident_id: str, state: dict[str, Any]) -> None:
        verification = state.get("verification") or {}
        resolved_at = verification.get("resolved_at")
        outcome = state.get("outcome") or "escalated"
        fields: dict[str, Any] = {"status": "closed", "outcome": outcome, "closed_at": self.clock()}
        if resolved_at:
            fields["resolved_at"] = datetime.fromisoformat(str(resolved_at))
        await self.store.update_incident(incident_id, **fields)
        await self.store.append(
            incident_id,
            "closed",
            {"outcome": outcome, "escalation_reason": state.get("escalation_reason")},
        )
        metrics.INCIDENTS.labels(metrics.label(), outcome).inc()
        log.info("incident %s closed: %s", incident_id, outcome)

    async def refresh_open(self) -> None:
        try:
            metrics.OPEN_INCIDENTS.labels(metrics.label()).set(await self.store.open_count())
        except Exception:  # noqa: BLE001 - a gauge must never break the worker
            log.warning("could not count open incidents", exc_info=True)

    async def process_one(self) -> None:
        incident_id, graph_input = await self.queue.get()
        try:
            await self.run(incident_id, graph_input)
        finally:
            await self.refresh_open()
            self.queue.task_done()

    async def drain(self) -> None:
        """Run queued work until the queue is empty (tests; the service uses worker())."""
        while not self.queue.empty():
            await self.process_one()

    async def worker(self) -> None:
        while True:
            await self.process_one()

    # --- approval -----------------------------------------------------------------------------

    async def decide(self, proposal_id: str, body: dict[str, Any]) -> dict[str, Any]:
        proposal = await self.store.proposal(proposal_id)
        if not proposal:
            raise DecisionError(404, "unknown proposal")
        if proposal["status"] != "pending":
            raise DecisionError(409, f"proposal already {proposal['status']}")
        decision = body.get("decision")
        approver = str(body.get("approver") or "").strip()
        reason = str(body.get("reason") or "").strip() or None
        tokens = body.get("tokens") or []
        if decision not in ("approve", "reject"):
            raise DecisionError(422, "decision must be approve or reject")
        if not approver:
            raise DecisionError(422, "approver is required")
        if decision == "reject":
            if not reason:
                raise DecisionError(422, "a rejection needs a reason")
            tokens = []
        else:
            actions = proposal["actions"] or []
            if not isinstance(tokens, list) or len(tokens) != len(actions):
                raise DecisionError(422, f"need exactly {len(actions)} token(s), one per action")
            if not all(isinstance(t, str) and t.count(".") == 2 for t in tokens):
                raise DecisionError(422, "tokens must be signed JWTs (make review)")
        status = "approved" if decision == "approve" else "rejected"
        if not await self.store.decide_proposal(proposal_id, status, approver, reason):
            raise DecisionError(409, "proposal was decided meanwhile")
        resume = {"decision": decision, "by": approver, "reason": reason, "tokens": tokens}
        await self.queue.put((proposal["incident_id"], Command(resume=resume)))
        return {
            "proposal_id": proposal_id,
            "status": status,
            "incident_id": proposal["incident_id"],
        }

    async def expire_proposals(self) -> list[str]:
        """Pending proposals older than the approval timeout resume as 'timeout'."""
        limit = self.settings.approval_timeout_min
        expired: list[str] = []
        for p in await self.store.stale_proposals(self.clock() - timedelta(minutes=limit)):
            reason = f"no decision within {limit:g} min"
            if await self.store.decide_proposal(p["id"], "timeout", "orchestrator", reason):
                resume = {"decision": "timeout", "by": "orchestrator", "reason": reason}
                await self.queue.put((p["incident_id"], Command(resume=resume)))
                expired.append(p["id"])
        return expired

    async def timeout_loop(self, every_s: float = 15) -> None:
        while True:
            await asyncio.sleep(every_s)
            try:
                await self.expire_proposals()
            except Exception:
                log.exception("proposal timeout check failed")

    # --- restart ------------------------------------------------------------------------------

    async def recover(self) -> list[str]:
        """Continue open incidents from their last checkpoint after a restart."""
        resumed: list[str] = []
        for incident in await self.store.active_incidents():
            iid = incident["id"]
            snapshot = await self.graph.aget_state(self.config(iid))
            if snapshot.interrupts:
                pending = [
                    p for p in await self.store.proposals("pending") if p["incident_id"] == iid
                ]
                if not pending:
                    # Decided, but the resume (and its tokens, which are never stored) was lost.
                    reason = "decision lost in an orchestrator restart; tokens are not stored"
                    resume = {"decision": "timeout", "by": "orchestrator", "reason": reason}
                    await self.queue.put((iid, Command(resume=resume)))
                log.info("incident %s: waiting for approval (after restart)", iid)
            elif snapshot.next:
                await self.store.append(iid, "resumed", {"next": list(snapshot.next)})
                await self.queue.put((iid, None))
            else:  # never reached its first checkpoint
                await self.store.append(iid, "resumed", {"next": ["start"]})
                await self.queue.put((iid, await self.initial_state(iid)))
            resumed.append(iid)
        await self.refresh_open()
        if not resumed:
            await self.start_next()
        return resumed
