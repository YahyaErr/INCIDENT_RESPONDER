"""Parse Alertmanager webhooks into the few fields the orchestrator needs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class Alert:
    name: str
    service: str
    severity: str
    status: str  # firing | resolved
    starts_at: str  # as sent (identity together with the fingerprint)
    fingerprint: str
    summary: str

    @property
    def started(self) -> datetime:
        return parse_time(self.starts_at)

    @property
    def opens_incident(self) -> bool:
        """info alerts (deploy restarts) are context: attached to an incident, never open one."""
        return self.status == "firing" and self.severity != "info"

    def record(self) -> dict[str, Any]:
        return {
            "alertname": self.name,
            "service": self.service,
            "severity": self.severity,
            "status": self.status,
            "starts_at": self.starts_at,
            "fingerprint": self.fingerprint,
            "summary": self.summary,
        }


def parse_time(value: str) -> datetime:
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def parse_webhook(body: dict[str, Any]) -> list[Alert]:
    out: list[Alert] = []
    for raw in body.get("alerts") or []:
        labels = raw.get("labels") or {}
        annotations = raw.get("annotations") or {}
        out.append(
            Alert(
                name=str(labels.get("alertname", "")),
                service=str(labels.get("service", "")),
                severity=str(labels.get("severity", "")),
                status=str(raw.get("status", "")),
                starts_at=str(raw.get("startsAt", "")),
                fingerprint=str(raw.get("fingerprint", "")),
                summary=str(annotations.get("summary", ""))[:300],
            )
        )
    return out
