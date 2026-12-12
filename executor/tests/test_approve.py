"""scripts/keys.py and scripts/approve.py (host side) against the executor's token checks."""

import importlib.util
import os
import pty
import stat
import termios
import time
from pathlib import Path

import pytest

from executor.canonical import params_hash
from executor.tokens import PublicKey, verify

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


keys = load("keys")
approve = load("approve")


def test_keys_layout_and_modes(tmp_path):
    base = tmp_path / "approver"
    fp, created = keys.generate(base)
    priv, pub = keys.paths(base)
    assert created and fp.startswith("SHA256:")
    assert stat.S_IMODE(priv.stat().st_mode) == 0o600
    assert stat.S_IMODE(pub.stat().st_mode) == 0o644
    assert stat.S_IMODE(base.stat().st_mode) == 0o700
    assert stat.S_IMODE(pub.parent.stat().st_mode) == 0o755
    # the mounted folder holds the public key only
    assert [p.name for p in pub.parent.iterdir()] == ["approver.pub"]
    assert b"PRIVATE" not in pub.read_bytes()


def test_keys_are_kept_unless_forced(tmp_path):
    base = tmp_path / "approver"
    fp1, _ = keys.generate(base)
    fp2, created = keys.generate(base)
    assert (fp2, created) == (fp1, False)
    fp3, created = keys.generate(base, force=True)
    assert created and fp3 != fp1


def test_approved_token_passes_the_executor_checks(tmp_path):
    base = tmp_path / "approver"
    keys.generate(base)
    priv, pub = keys.paths(base)
    params = {"service": "payments", "tag": "1.0.0"}
    claims = approve.build_claims("rollback", "inc-0001", params, "alice", 1_900_000_000)
    assert claims["exp"] - claims["iat"] == 300
    token = approve.sign(claims, priv.read_bytes())
    fresh = approve.build_claims("rollback", "inc-0001", params, "alice", int(time.time()))
    got = verify(approve.sign(fresh, priv.read_bytes()), PublicKey(str(pub)).get())
    assert got.params_hash == params_hash("rollback", params, "inc-0001")
    assert got.approver == "alice" and got.incident_id == "inc-0001"
    assert token.count(".") == 2


@pytest.mark.parametrize(
    "text", ["[1, 2]", "not json", '{"incident_id": "inc-1", "service": "orders"}']
)
def test_params_validation(text):
    with pytest.raises(approve.Abort):
        approve.parse_params(text)


def test_params_object():
    assert approve.parse_params('{"service": "orders"}') == {"service": "orders"}


@pytest.mark.parametrize(("typed", "expected"), [(b"y\n", True), (b"n\n", False), (b"\n", False)])
def test_ask_reads_a_real_terminal(typed: bytes, expected: bool) -> None:
    # A pseudo-terminal behaves like a real one: not seekable (mode "r+" used to fail on it).
    master, slave = pty.openpty()
    attrs = termios.tcgetattr(slave)
    attrs[3] &= ~termios.ECHO  # only the question comes back, not the typed answer
    termios.tcsetattr(slave, termios.TCSANOW, attrs)
    try:
        os.write(master, typed)
        assert approve.ask("Approve? ", tty=os.ttyname(slave)) is expected
        assert os.read(master, 100).endswith(b"Approve? ")
    finally:
        os.close(master)
        os.close(slave)


def test_ask_without_a_terminal_aborts(tmp_path: Path) -> None:
    with pytest.raises(approve.Abort, match="approval needs a terminal"):
        approve.ask("Approve? ", tty=str(tmp_path))  # cannot be opened as a terminal
