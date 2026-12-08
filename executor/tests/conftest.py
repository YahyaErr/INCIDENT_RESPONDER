"""Shared fixtures: a throwaway Ed25519 key pair, a token factory and an executor app whose
actions are faked (no Docker, deployer or Postgres)."""

import os
import time
import uuid
from pathlib import Path

os.environ.setdefault("METRICS_PORT", "0")  # random port for the app's metrics server
os.environ.setdefault("CONTROL_TOKEN", "")

import jwt  # noqa: E402
import pytest  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from executor.actions import Outcome, Plan  # noqa: E402
from executor.canonical import params_hash, split_body  # noqa: E402

CATALOG = Path(__file__).resolve().parents[2] / "catalog"


@pytest.fixture
def keypair(tmp_path):
    private = Ed25519PrivateKey.generate()
    pub_path = tmp_path / "approver.pub"
    pub_path.write_bytes(
        private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    return private, pub_path


def sign(private, action_name: str, body: dict, /, **override) -> str:
    action = action_name
    incident_id, params = split_body(body)
    now = int(time.time())
    claims = {
        "jti": str(uuid.uuid4()),
        "action": action,
        "params_hash": params_hash(action, params, incident_id),
        "incident_id": incident_id,
        "approver": "tester",
        "iat": now,
        "exp": now + 300,
    }
    claims.update(override)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, private, algorithm="EdDSA")


@pytest.fixture
def token(keypair):
    private, _ = keypair

    def make(action: str, body: dict, **override) -> str:
        return sign(private, action, body, **override)

    return make


class FakeActions:
    """Stands in for executor.actions.Actions: records runs, optional refusal at step 6."""

    def __init__(self) -> None:
        self.runs: list[tuple[str, dict]] = []
        self.refuse = None
        self.ok = True

    async def check(self, action, body):
        if self.refuse is not None:
            raise self.refuse
        return Plan(checks={"fake": True})

    async def run(self, action, body, plan, approver):
        self.runs.append((action, body.model_dump()))
        return Outcome(self.ok, {"ran": action}, {"before": 1}, {"after": 2})


@pytest.fixture
def client(tmp_path, keypair):
    from fastapi.testclient import TestClient

    from executor import main

    main.settings.data_dir = str(tmp_path / "data")
    main.settings.catalog_dir = str(CATALOG)
    main.settings.approver_public_key = str(keypair[1])
    with TestClient(main.app) as c:
        c.fake = FakeActions()
        main.app.state.actions = c.fake
        c.state = main.app.state
        yield c
