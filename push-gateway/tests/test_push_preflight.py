"""Read-only preflight tests; no production DB or network access."""
import base64
from pathlib import Path
import sqlite3
from contextlib import closing
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from push_preflight import (
    PreflightError, REQUIRED_MODULES, _database_check, run_preflight,
)

SCHEMA = """
CREATE TABLE registrations (
 node TEXT PRIMARY KEY, app_package TEXT, account_jid TEXT,
 publisher_domain TEXT, endpoint TEXT, p256dh TEXT,
 auth_secret TEXT, publish_secret TEXT, disabled_at INTEGER
);
"""


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.base = self.root / "code"
        self.state = self.root / "state"
        self.base.mkdir()
        self.state.mkdir(mode=0o700)
        self.uid = __import__("os").getuid()
        for module in REQUIRED_MODULES:
            (self.base / module).write_text("# offline test\n")
            (self.base / module).chmod(0o444)
        private = ec.generate_private_key(ec.SECP256R1())
        self.private = self.state / "vapid_private.pem"
        self.public = self.state / "vapid_public.key"
        self.private.write_bytes(private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))
        self.public.write_bytes(base64.urlsafe_b64encode(private.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )).rstrip(b"=") + b"\n")
        self.private.chmod(0o600)
        self.public.chmod(0o600)
        self.db = self.state / "push.db"
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript(SCHEMA)
        self.db.chmod(0o600)

    def tearDown(self):
        self.tmp.cleanup()

    def test_readonly_preflight_without_queue(self):
        before = {p.name: p.read_bytes() for p in self.state.iterdir()}
        result = run_preflight(self.base, self.state, self.uid)
        after = {p.name: p.read_bytes() for p in self.state.iterdir()}
        self.assertEqual(before, after)
        self.assertIn("NOT INITIALIZED", result["QUEUE SCHEMA"])

    def test_existing_queue(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TABLE delivery_queue
              (id INTEGER PRIMARY KEY, node TEXT, status TEXT, next_attempt_at INT,
               lease_until INT, expires_at INT, attempts INT)""")
        self.assertIn("AVAILABLE", _database_check(self.db, self.uid))

    def test_missing_db_no_creation(self):
        self.db.unlink()
        with self.assertRaises(PreflightError):
            _database_check(self.db, self.uid)
        self.assertFalse(self.db.exists())

    def test_bad_public_key_rejected(self):
        self.public.write_text("BAD\n")
        with self.assertRaisesRegex(PreflightError, "VAPID public/private"):
            run_preflight(self.base, self.state, self.uid)

    def test_private_key_world_readable_rejected(self):
        self.private.chmod(0o644)
        with self.assertRaisesRegex(PreflightError, "group/other"):
            run_preflight(self.base, self.state, self.uid)

    def test_service_writable_code_rejected(self):
        (self.base / REQUIRED_MODULES[0]).chmod(0o644)
        with self.assertRaisesRegex(PreflightError, "service account can modify"):
            run_preflight(self.base, self.state, self.uid)

    def test_symlinked_private_key_rejected(self):
        self.private.rename(self.state / "vapid_stashed.pem")
        self.private.symlink_to(self.state / "vapid_stashed.pem")
        with self.assertRaisesRegex(PreflightError, "symlink"):
            run_preflight(self.base, self.state, self.uid)

    def test_bad_database_schema_rejected(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DROP TABLE registrations")
        with self.assertRaisesRegex(PreflightError, "registration schema"):
            run_preflight(self.base, self.state, self.uid)

    def test_invalid_queue_schema_rejected(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE delivery_queue (id INTEGER)")
        with self.assertRaisesRegex(PreflightError, "queue schema"):
            run_preflight(self.base, self.state, self.uid)

    def test_no_network_calls(self):
        with patch("socket.create_connection", side_effect=AssertionError("network")), \
             patch("socket.getaddrinfo", side_effect=AssertionError("DNS")):
            result = run_preflight(self.base, self.state, self.uid)
        self.assertEqual(result["NETWORK"], "NOT USED")


if __name__ == "__main__":
    unittest.main()
