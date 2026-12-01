import base64
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from push_core import RegistrationError, RegistrationStore, validate_endpoint

SCHEMA = """
CREATE TABLE registrations (
 node TEXT PRIMARY KEY NOT NULL,
 app_package TEXT NOT NULL, account_jid TEXT NOT NULL,
 publisher_domain TEXT NOT NULL, endpoint TEXT NOT NULL,
 p256dh TEXT NOT NULL, auth_secret TEXT NOT NULL,
 publish_secret TEXT,
 created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
 updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
 disabled_at INTEGER, last_success_at INTEGER,
 failure_count INTEGER NOT NULL DEFAULT 0,
 UNIQUE(app_package, account_jid, endpoint)
);
"""


def b64(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "push.db"
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.executescript(SCHEMA)
        self.store = RegistrationStore(self.db_path, {"fcm.googleapis.com", "example.org"}, allowed_domains={"example.org", "example.net"})
        key = ec.generate_private_key(ec.SECP256R1()).public_key()
        pub = key.public_bytes(serialization.Encoding.X962,
                               serialization.PublicFormat.UncompressedPoint)
        self.pub = b64(pub)
        self.auth = b64(b"0" * 16)
        self.endpoint = "https://fcm.googleapis.com/fcm/send/not-a-real-token"

    def register(self, app="com.librespan", jid="one@example.net", endpoint=None):
        return self.store.register(app_package=app, account_jid=jid,
                                   endpoint=endpoint or self.endpoint,
                                   p256dh=self.pub, auth_secret=self.auth)

    def test_two_apps_and_domains_stay_separate(self):
        a = self.register()
        b = self.register("com.librespan.debug", "one@example.org", "https://example.org/device/2")
        self.assertNotEqual(a.node, b.node)
        self.assertNotEqual(a.secret, b.secret)
        self.assertIsNotNone(self.store.authorized_subscription(a.node, "example.net", a.secret))
        self.assertIsNone(self.store.authorized_subscription(a.node, "example.org", a.secret))
        self.assertIsNone(self.store.authorized_subscription(b.node, "example.net", b.secret))
        self.assertIsNone(self.store.authorized_subscription(a.node, "one@example.net/client", a.secret))

    def test_secret_mandatory_and_stable_reregistration(self):
        a = self.register()
        b = self.register()
        self.assertEqual(a, b)
        self.assertIsNone(self.store.authorized_subscription(a.node, "example.net", ""))
        self.assertIsNone(self.store.authorized_subscription(a.node, "example.net", a.secret + "!"))

    def test_unregistration_is_account_scoped(self):
        a = self.register()
        self.assertFalse(self.store.disable(node=a.node, account_jid="other@example.net", app_package="com.librespan"))
        self.assertTrue(self.store.disable(node=a.node, account_jid="one@example.net", app_package="com.librespan"))
        self.assertIsNone(self.store.authorized_subscription(a.node, "example.net", a.secret))

    def test_reregister_after_disable_rotates_credentials(self):
        old = self.register()
        self.assertTrue(self.store.disable(node=old.node, account_jid="one@example.net",
                                            app_package="com.librespan"))
        new = self.register()
        self.assertNotEqual(new.node, old.node)
        self.assertNotEqual(new.secret, old.secret)
        self.assertIsNone(self.store.authorized_subscription(old.node, "example.net", old.secret))
        self.assertIsNotNone(self.store.authorized_subscription(new.node, "example.net", new.secret))

    def test_bad_endpoints_rejected(self):
        for url in ("http://fcm.googleapis.com/fcm/send/id", "https://localhost/x",
                    "https://127.0.0.1/x", "https://fcm.googleapis.com.evil.org/x",
                    "https://user@fcm.googleapis.com/x", "https://fcm.googleapis.com:8000/x",
                    "https://fcm.googleapis.com/x#frag", "https://fcm.googleapis.com/\\evil"):
            with self.subTest(url=url), self.assertRaises(RegistrationError):
                self.register(endpoint=url)

    def test_bad_key_or_unknown_app_rejected(self):
        with self.assertRaises(RegistrationError):
            self.store.register(app_package="evil.app", account_jid="one@example.net",
                endpoint=self.endpoint, p256dh=self.pub, auth_secret=self.auth)
        with self.assertRaises(RegistrationError):
            self.store.register(app_package="com.librespan", account_jid="one@example.net",
                endpoint=self.endpoint, p256dh="invalid", auth_secret=self.auth)

    def test_database_integrity(self):
        self.register()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
