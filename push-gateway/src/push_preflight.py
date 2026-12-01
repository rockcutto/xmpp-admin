"""Read-only operational preflight for LibreSpan Push Gateway v0.6.

No network calls. No migrations. No config writes. No delivery attempts.
Run under the dedicated librespan-push account, NOT as root.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import base64
import hmac
import os
from pathlib import Path
import sqlite3
import stat
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

REQUIRED_MODULES = (
    "push_core.py", "push_protocol.py", "push_delivery.py",
    "push_gateway.py", "push_component.py", "push_worker.py",
    "push_run.py", "push_init.py",
)
REGISTRATION_COLUMNS = frozenset({
    "node", "app_package", "account_jid", "publisher_domain",
    "endpoint", "p256dh", "auth_secret", "publish_secret", "disabled_at",
})
QUEUE_COLUMNS = frozenset({
    "id", "node", "status", "next_attempt_at", "lease_until",
    "expires_at", "attempts",
})


class PreflightError(Exception):
    pass


def _require_regular_private_file(path: Path, label: str, uid: int) -> None:
    if path.is_symlink():
        raise PreflightError(f"{label}: symlink not permitted")
    try:
        mode = path.stat()
    except OSError as exc:
        raise PreflightError(f"{label}: inaccessible") from exc
    if not stat.S_ISREG(mode.st_mode):
        raise PreflightError(f"{label}: expected a regular file")
    if mode.st_uid != uid:
        raise PreflightError(f"{label}: unexpected owner")
    if mode.st_mode & 0o077:
        raise PreflightError(f"{label}: group/other access must be disabled")


def _check_code(base: Path, uid: int) -> None:
    for name in REQUIRED_MODULES:
        path = base / name
        if path.is_symlink() or not path.is_file():
            raise PreflightError("code: missing or symlinked module " + name)
        mode = path.stat()
        if (mode.st_uid == uid and (mode.st_mode & stat.S_IWUSR)) or mode.st_mode & 0o022:
            raise PreflightError("code: service account can modify " + name)


def _check_vapid(private_path: Path, public_path: Path, uid: int) -> None:
    _require_regular_private_file(private_path, "VAPID private key", uid)
    _require_regular_private_file(public_path, "VAPID public key", uid)
    try:
        key = serialization.load_pem_private_key(private_path.read_bytes(), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
            raise PreflightError("VAPID key must be P-256")
        point = key.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        derived = base64.urlsafe_b64encode(point).rstrip(b"=")
        recorded = public_path.read_bytes().strip()
        if not hmac.compare_digest(derived, recorded):
            raise PreflightError("VAPID public/private key mismatch")
    except (ValueError, TypeError, OSError) as exc:
        raise PreflightError("VAPID key invalid or unreadable") from exc


def _database_check(path: Path, uid: int) -> str:
    _require_regular_private_file(path, "SQLite DB", uid)
    # 'mode=ro' prevents SQLite from creating a new database by mistake.
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=4)) as db:
            result = db.execute("PRAGMA quick_check").fetchone()
            if result != ("ok",):
                raise PreflightError("SQLite integrity check failed")
            regs = {row[1] for row in db.execute("PRAGMA table_info(registrations)")}
            if not REGISTRATION_COLUMNS.issubset(regs):
                raise PreflightError("SQLite registration schema incompatible")
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if "delivery_queue" not in tables:
                return "NOT INITIALIZED (expected until migration is approved)"
            jobs = {row[1] for row in db.execute("PRAGMA table_info(delivery_queue)")}
            if not QUEUE_COLUMNS.issubset(jobs):
                raise PreflightError("SQLite delivery queue schema incompatible")
            return "AVAILABLE (not modified)"
    except sqlite3.Error as exc:
        raise PreflightError("SQLite unavailable or malformed") from exc


def run_preflight(base: Path, state_dir: Path, uid: int) -> dict[str, str]:
    if uid == 0:
        raise PreflightError("run as librespan-push, not root")
    if base.is_symlink() or state_dir.is_symlink():
        raise PreflightError("symlinked directories not permitted")
    if not base.is_dir() or not state_dir.is_dir():
        raise PreflightError("missing code or state directory")
    st = state_dir.stat()
    if st.st_uid != uid or st.st_mode & 0o077:
        raise PreflightError("state directory ownership/permissions unsafe")
    _check_code(base, uid)
    _check_vapid(state_dir / "vapid_private.pem", state_dir / "vapid_public.key", uid)
    queue_status = _database_check(state_dir / "push.db", uid)
    return {"IDENTITY": "OK", "MODULES": "OK", "VAPID": "OK", "SQLITE": "OK",
            "QUEUE SCHEMA": queue_status, "NETWORK": "NOT USED", "DATA": "UNCHANGED"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read-only gateway readiness checks")
    parser.add_argument("--base", type=Path, default=Path("/opt/librespan-push"))
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/librespan-push"))
    args = parser.parse_args(argv)
    try:
        result = run_preflight(args.base, args.state_dir, os.getuid())
    except PreflightError as exc:
        print("PREFLIGHT FAILED:", exc, file=sys.stderr)
        return 2
    print("=== OFFLINE PREFLIGHT v0.6 ===")
    for label, value in result.items():
        print(f"{label}: {value}")
    print("PREFLIGHT PASSED (OFFLINE ONLY)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
