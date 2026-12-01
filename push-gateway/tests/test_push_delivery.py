from __future__ import annotations

import asyncio
import ipaddress
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from push_delivery import DeliveryError, DeliveryQueue, PublicOnlyResolver, QueueFull, WebPushSender


REG_SCHEMA = """
CREATE TABLE registrations (
 node TEXT PRIMARY KEY, app_package TEXT NOT NULL, account_jid TEXT NOT NULL,
 publisher_domain TEXT NOT NULL, endpoint TEXT NOT NULL, p256dh TEXT NOT NULL,
 auth_secret TEXT NOT NULL, publish_secret TEXT, created_at INTEGER NOT NULL DEFAULT 0,
 updated_at INTEGER NOT NULL DEFAULT 0, disabled_at INTEGER, last_success_at INTEGER,
 failure_count INTEGER NOT NULL DEFAULT 0
)
"""


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "push.db"
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(REG_SCHEMA)
            db.execute("""INSERT INTO registrations
                (node,app_package,account_jid,publisher_domain,endpoint,p256dh,auth_secret,publish_secret)
                VALUES (?,?,?,?,?,?,?,?)""",
                ("n" * 32, "com.librespan", "alice@example.org", "example.org",
                 "https://fcm.googleapis.com/fcm/send/test", "p" * 87, "a" * 22, "s" * 32))
        self.queue = DeliveryQueue(self.db_path, dedupe_seconds=5, queue_ttl=300,
                                   max_pending=3, max_pending_per_node=2, max_per_minute=10)
        self.queue.initialize()

    def tearDown(self):
        self.temp.cleanup()

    def test_initialize_is_idempotent(self):
        self.queue.initialize()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_enqueue_and_dedupe_same_window(self):
        node = "n" * 32
        self.assertTrue(self.queue.enqueue(node, now=100))
        self.assertFalse(self.queue.enqueue(node, now=101))
        self.assertEqual(self.queue.stats().get("pending"), 1)

    def test_enqueue_new_window(self):
        node = "n" * 32
        self.assertTrue(self.queue.enqueue(node, now=100))
        self.assertTrue(self.queue.enqueue(node, now=105))

    def test_unknown_or_disabled_node_rejected(self):
        with self.assertRaises(DeliveryError):
            self.queue.enqueue("x" * 32, now=100)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE registrations SET disabled_at=1 WHERE node=?", ("n" * 32,))
        with self.assertRaises(DeliveryError):
            self.queue.enqueue("n" * 32, now=100)

    def test_queue_capacity_is_bounded(self):
        node = "n" * 32
        self.queue.enqueue(node, now=100)
        self.queue.enqueue(node, now=105)
        with self.assertRaises(QueueFull):
            self.queue.enqueue(node, now=110)

    def test_claim_marks_sending_and_increments_attempt(self):
        self.queue.enqueue("n" * 32, now=100)
        jobs = self.queue.claim_due(now=100)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].attempts, 1)
        self.assertEqual(self.queue.stats().get("sending"), 1)

    def test_stale_lease_is_reclaimed(self):
        self.queue.enqueue("n" * 32, now=100)
        first = self.queue.claim_due(now=100, lease_seconds=10)
        second = self.queue.claim_due(now=111, lease_seconds=10)
        self.assertEqual(first[0].job_id, second[0].job_id)
        self.assertEqual(second[0].attempts, 2)

    def test_success_completes(self):
        self.queue.enqueue("n" * 32, now=100)
        job = self.queue.claim_due(now=100)[0]
        self.queue.complete(job.job_id, "sent", now=101, http_status=201)
        self.assertEqual(self.queue.stats().get("sent"), 1)

    def test_transient_error_uses_backoff(self):
        self.queue.enqueue("n" * 32, now=100)
        job = self.queue.claim_due(now=100)[0]
        self.queue.complete(job.job_id, "transient", now=101, http_status=503)
        self.assertEqual(self.queue.claim_due(now=105), [])
        self.assertEqual(len(self.queue.claim_due(now=106)), 1)

    def test_gone_endpoint_disables_registration(self):
        self.queue.enqueue("n" * 32, now=100)
        job = self.queue.claim_due(now=100)[0]
        self.queue.complete(job.job_id, "gone", now=101, http_status=410)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            disabled = db.execute("SELECT disabled_at FROM registrations WHERE node=?",
                                  ("n" * 32,)).fetchone()[0]
        self.assertEqual(disabled, 101)
        self.assertEqual(self.queue.stats().get("gone"), 1)

    def test_expired_job_not_claimed(self):
        self.queue.enqueue("n" * 32, now=100)
        self.assertEqual(self.queue.claim_due(now=401), [])
        self.assertEqual(self.queue.stats().get("expired"), 1)

    def test_subscription_only_for_active_node(self):
        self.assertEqual(self.queue.get_subscription("n" * 32)["endpoint"],
                         "https://fcm.googleapis.com/fcm/send/test")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE registrations SET disabled_at=1 WHERE node=?", ("n" * 32,))
        self.assertIsNone(self.queue.get_subscription("n" * 32))

    def test_endpoint_allowlist_and_scheme(self):
        sender = WebPushSender(private_key_path="unused", vapid_subject="https://example.org",
                               allowed_hosts={"fcm.googleapis.com"})
        self.assertEqual(sender.validate_endpoint("https://fcm.googleapis.com/fcm/send/a?t=b"),
                         "https://fcm.googleapis.com/fcm/send/a?t=b")
        for endpoint in (
            "http://fcm.googleapis.com/fcm/send/a",
            "https://127.0.0.1/x",
            "https://evil.example/x",
            "https://user@fcm.googleapis.com/x",
            "https://fcm.googleapis.com:444/x",
            "https://fcm.googleapis.com/x#fragment",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(DeliveryError):
                sender.validate_endpoint(endpoint)

    def test_public_resolver_rejects_private_ip(self):
        class FakeLoop:
            async def getaddrinfo(self, *args, **kwargs):
                return [(2, 1, 6, "", ("127.0.0.1", 443))]
        resolver = PublicOnlyResolver()
        with patch("asyncio.get_running_loop", return_value=FakeLoop()):
            with self.assertRaises(OSError):
                asyncio.run(resolver.resolve("attacker.example", 443))

    def test_public_resolver_accepts_public_ip(self):
        class FakeLoop:
            async def getaddrinfo(self, *args, **kwargs):
                return [(2, 1, 6, "", ("8.8.8.8", 443))]
        resolver = PublicOnlyResolver()
        with patch("asyncio.get_running_loop", return_value=FakeLoop()):
            result = asyncio.run(resolver.resolve("fcm.googleapis.com", 443))
        self.assertEqual(result[0]["host"], "8.8.8.8")

    def test_prune_old_terminal_rows(self):
        self.queue.enqueue("n" * 32, now=100)
        job = self.queue.claim_due(now=100)[0]
        self.queue.complete(job.job_id, "sent", now=101)
        self.assertEqual(self.queue.prune(now=1000, retention_seconds=100), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
