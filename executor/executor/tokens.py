"""Approval tokens: Ed25519-signed JWTs (EdDSA) made on the host by scripts/approve.py.

Claims: jti (uuid4), action, params_hash, incident_id, approver, iat, exp (iat + 5 min at most).
The executor holds only the public key; the private key never enters a container.
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key

REQUIRED = ["jti", "action", "params_hash", "incident_id", "approver", "iat", "exp"]
MAX_LIFETIME = 300  # seconds between iat and exp
LEEWAY = 10  # clock skew tolerated on exp/iat
JTI = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class TokenError(Exception):
    """Signature, expiry or claim-format problem: HTTP 401."""


@dataclass(frozen=True)
class Claims:
    jti: str
    action: str
    params_hash: str
    incident_id: str
    approver: str
    iat: int
    exp: int


class PublicKey:
    """The approver public key, re-read when the file changes (make keys needs no restart)."""

    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self._mtime: float | None = None
        self._key: Ed25519PublicKey | None = None

    def get(self) -> Ed25519PublicKey:
        try:
            mtime = os.stat(self.path).st_mtime
        except FileNotFoundError as exc:
            raise TokenError("approver public key is not configured (make keys)") from exc
        if self._key is None or mtime != self._mtime:
            key = load_pem_public_key(self.path.read_bytes())
            if not isinstance(key, Ed25519PublicKey):
                raise TokenError("approver public key is not an Ed25519 key")
            self._key, self._mtime = key, mtime
        return self._key


def verify(token: str, key: Ed25519PublicKey) -> Claims:
    """Step 1 of the gate: signature (EdDSA only), expiry, required claims and their format."""
    if not token:
        raise TokenError("missing bearer token")
    try:
        claims = jwt.decode(
            token,
            key=key,
            algorithms=["EdDSA"],
            options={"require": REQUIRED, "verify_iat": True},
            leeway=LEEWAY,
        )
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise TokenError(f"invalid token: {exc}") from exc
    if not isinstance(claims["iat"], int) or not isinstance(claims["exp"], int):
        raise TokenError("iat and exp must be integers")
    if claims["exp"] - claims["iat"] > MAX_LIFETIME:
        raise TokenError(f"token lifetime exceeds {MAX_LIFETIME}s")
    for name in ("jti", "action", "params_hash", "incident_id", "approver"):
        if not isinstance(claims[name], str) or not claims[name]:
            raise TokenError(f"claim {name} must be a non-empty string")
    if not JTI.match(claims["jti"]):
        raise TokenError("jti must be a uuid4")
    if not HEX64.match(claims["params_hash"]):
        raise TokenError("params_hash must be 64 hex characters")
    return Claims(**{name: claims[name] for name in REQUIRED})
