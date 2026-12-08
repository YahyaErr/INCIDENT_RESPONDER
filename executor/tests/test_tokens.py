import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from executor.tokens import PublicKey, TokenError, verify

from .conftest import sign

BODY = {"incident_id": "inc-1", "service": "orders"}


def key(keypair):
    return PublicKey(str(keypair[1])).get()


def test_valid_token(keypair):
    claims = verify(sign(keypair[0], "restart", BODY), key(keypair))
    assert claims.action == "restart" and claims.incident_id == "inc-1"


def test_expired_token(keypair):
    now = int(time.time())
    t = sign(keypair[0], "restart", BODY, iat=now - 400, exp=now - 100)
    with pytest.raises(TokenError, match="expired"):
        verify(t, key(keypair))


def test_bad_signature(keypair):
    other = Ed25519PrivateKey.generate()
    with pytest.raises(TokenError, match="invalid token"):
        verify(sign(other, "restart", BODY), key(keypair))


def test_tampered_payload(keypair):
    head, _, sig = sign(keypair[0], "restart", BODY).split(".")
    forged = jwt.encode({"x": 1}, "k" * 32, algorithm="HS256").split(".")[1]
    with pytest.raises(TokenError):
        verify(f"{head}.{forged}.{sig}", key(keypair))


def test_other_algorithms_are_rejected(keypair):
    now = int(time.time())
    claims = {
        "jti": str(uuid.uuid4()),
        "action": "restart",
        "params_hash": "0" * 64,
        "incident_id": "inc-1",
        "approver": "x",
        "iat": now,
        "exp": now + 60,
    }
    unsigned = jwt.encode(claims, None, algorithm="none")
    with pytest.raises(TokenError):
        verify(unsigned, key(keypair))


def test_lifetime_over_five_minutes(keypair):
    now = int(time.time())
    with pytest.raises(TokenError, match="lifetime"):
        verify(sign(keypair[0], "restart", BODY, iat=now, exp=now + 3600), key(keypair))


@pytest.mark.parametrize(
    "claim", ["jti", "action", "params_hash", "incident_id", "approver", "iat", "exp"]
)
def test_missing_claim(keypair, claim):
    with pytest.raises(TokenError):
        verify(sign(keypair[0], "restart", BODY, **{claim: None}), key(keypair))


def test_jti_must_be_uuid4(keypair):
    with pytest.raises(TokenError, match="uuid4"):
        verify(sign(keypair[0], "restart", BODY, jti="reused"), key(keypair))


def test_missing_public_key(tmp_path):
    with pytest.raises(TokenError, match="not configured"):
        PublicKey(str(tmp_path / "nope.pub")).get()


def test_empty_token(keypair):
    with pytest.raises(TokenError, match="missing"):
        verify("", key(keypair))
