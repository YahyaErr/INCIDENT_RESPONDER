#!/usr/bin/env python3
"""Approver key pair for executor tokens (make keys [force=1]). Runs on the host only.

    secrets/approver/approver.key          Ed25519 private key (PKCS#8 PEM), mode 600. Never
                                           mounted into any container; read only by approve.py.
    secrets/approver/public/approver.pub   public key (SPKI PEM), mode 644. This folder is the
                                           only approver path mounted (into the executor, which
                                           re-reads the key when the file changes).

An existing key pair is kept unless --force: rotating invalidates every token already issued.
Run with the executor's environment (cryptography): uv run --package executor python scripts/keys.py
"""

import argparse
import base64
import hashlib
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "secrets" / "approver"


def paths(base: Path) -> tuple[Path, Path]:
    return base / "approver.key", base / "public" / "approver.pub"


def fingerprint(public: Ed25519PublicKey) -> str:
    raw = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")


def _write(path: Path, data: bytes, mode: int) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)  # atomic: the executor never reads a half-written key


def generate(base: Path, force: bool = False) -> tuple[str, bool]:
    """(fingerprint, created). Keeps an existing pair unless force."""
    priv_path, pub_path = paths(base)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    pub_path.parent.mkdir(mode=0o755, exist_ok=True)
    os.chmod(pub_path.parent, 0o755)
    if priv_path.exists() and not force:
        key = serialization.load_pem_private_key(priv_path.read_bytes(), None)
        return fingerprint(key.public_key()), False
    key = Ed25519PrivateKey.generate()
    _write(
        priv_path,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        0o600,
    )
    _write(
        pub_path,
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        ),
        0o644,
    )
    return fingerprint(key.public_key()), True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--force", action="store_true", help="replace an existing key pair")
    args = ap.parse_args()
    fp, created = generate(DIR, args.force)
    priv, pub = paths(DIR)
    if created:
        print(f"approver key pair created ({fp})")
        print(f"  private: {priv.relative_to(ROOT)} (host only, never mounted)")
        print(f"  public:  {pub.relative_to(ROOT)} (mounted read-only into the executor)")
        if args.force:
            print("  tokens signed with the previous key are now refused (401)")
    else:
        print(f"approver key pair exists ({fp}); kept. Rotate with: make keys force=1")
    return 0


if __name__ == "__main__":
    sys.exit(main())
