"""v0.5 offline worker regressions. Never opens a network connection."""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from push_delivery import DeliveryQueue
from push_worker import PushDeliveryWorker, WorkerConfigurationError

REG_SCHEMA = """
CREATE TABLE registrations (
    node TEXT PRIMARY KEY, app_package TEXT NOT NULL, account_jid TEXT NOT NULL,
    publisher_domain TEXT NOT NULL, endpoint TEXT NOT NULL, p256dh TEXT NOT NULL,
    auth_secret TEXT NOT NULL, publish_secret TEXT,
    created_at INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL DEFAULT 0,
    disabled_at INTEGER, last_success_at INTEGER,
    failure_count INTEGER NOT NULL DEFAULT 0
)
"""
NODE = 'n' * 32


class FakeSender:
    timeout_seconds = 12

    def __init__(self, codes=(201,)):
        self.codes = list(codes)
        self.calls = []

    async def send(self, subscription):
        self.calls.append(subscription['endpoint'])
        return self.codes.pop(0)


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / 'push.db'
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(REG_SCHEMA)
            db.execute(
                "INSERT INTO registrations "
                "(node,app_package,account_jid,publisher_domain,endpoint,p256dh,auth_secret) "
                "VALUES (?,?,?,?,?,?,?)",
                (NODE, 'com.librespan', 'alice@example.org', 'example.org',
                 'https://fcm.googleapis.com/fcm/send/offline', 'p'*87, 'a'*22),
            )
        self.queue = DeliveryQueue(self.db, dedupe_seconds=5, queue_ttl=300)
        self.queue.initialize()

    def tearDown(self):
        self.temp.cleanup()

    async def test_read_only_validation(self):
        worker = PushDeliveryWorker(self.queue, FakeSender())
        before = self.db.read_bytes()
        worker.validate_database()
        self.assertEqual(self.db.read_bytes(), before)

    async def test_missing_queue_schema_rejected_without_migration(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DROP TABLE delivery_queue')
        worker = PushDeliveryWorker(self.queue, FakeSender())
        with self.assertRaises(WorkerConfigurationError):
            worker.validate_database()
        with closing(sqlite3.connect(self.db)) as db, db:
            self.assertFalse(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='delivery_queue'"
            ).fetchone())

    async def test_wrong_registration_schema_rejected(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DROP TABLE registrations')
            db.execute('CREATE TABLE registrations (node TEXT)')
        worker = PushDeliveryWorker(self.queue, FakeSender())
        with self.assertRaises(WorkerConfigurationError):
            worker.validate_database()

    async def test_single_claim_and_success(self):
        self.queue.enqueue(NODE, now=100)
        self.queue.enqueue(NODE, now=105)
        sender = FakeSender((201, 201))
        worker = PushDeliveryWorker(self.queue, sender)
        with patch('push_delivery.time.time', return_value=105):
            self.assertEqual(await worker.run_one(), 1)
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(self.queue.stats().get('sent'), 1)
        self.assertEqual(self.queue.stats().get('pending'), 1)
        self.assertEqual(worker.metrics().claimed, 1)
        self.assertEqual(worker.metrics().cycles, 1)

    async def test_two_runs_not_claimed_as_one_batch(self):
        self.queue.enqueue(NODE, now=100)
        self.queue.enqueue(NODE, now=105)
        sender = FakeSender((201, 201))
        worker = PushDeliveryWorker(self.queue, sender)
        with patch('push_delivery.time.time', return_value=105):
            self.assertEqual(await worker.run_one(), 1)
            self.assertEqual(await worker.run_one(), 1)
        self.assertEqual(self.queue.stats().get('sent'), 2)
        self.assertEqual(len(sender.calls), 2)

    async def test_no_jobs_no_send(self):
        sender = FakeSender()
        worker = PushDeliveryWorker(self.queue, sender)
        self.assertEqual(await worker.run_one(), 0)
        self.assertEqual(sender.calls, [])

    async def test_retry_after_http_503(self):
        self.queue.enqueue(NODE, now=100)
        sender = FakeSender((503, 201))
        worker = PushDeliveryWorker(self.queue, sender)
        with patch('push_delivery.time.time', return_value=100):
            self.assertEqual(await worker.run_one(), 1)
        self.assertEqual(self.queue.stats().get('pending'), 1)
        with patch('push_delivery.time.time', return_value=104):
            self.assertEqual(await worker.run_one(), 0)
        with patch('push_delivery.time.time', return_value=105):
            self.assertEqual(await worker.run_one(), 1)
        self.assertEqual(self.queue.stats().get('sent'), 1)
        self.assertEqual(len(sender.calls), 2)

    async def test_410_disables_registration(self):
        self.queue.enqueue(NODE, now=100)
        worker = PushDeliveryWorker(self.queue, FakeSender((410,)))
        with patch('push_delivery.time.time', return_value=100):
            await worker.run_one()
        with closing(sqlite3.connect(self.db)) as db, db:
            self.assertIsNotNone(db.execute(
                'SELECT disabled_at FROM registrations WHERE node=?', (NODE,)
            ).fetchone()[0])

    async def test_timeout_exceeds_fixed_lease_rejected(self):
        sender = FakeSender()
        sender.timeout_seconds = 21
        with self.assertRaises(WorkerConfigurationError):
            PushDeliveryWorker(self.queue, sender)

    async def test_missing_sender_rejected(self):
        with self.assertRaises(WorkerConfigurationError):
            PushDeliveryWorker(self.queue, object())

    async def test_invalid_poll_interval_rejected(self):
        with self.assertRaises(WorkerConfigurationError):
            PushDeliveryWorker(self.queue, FakeSender(), poll_seconds=0)

    async def test_stop_prevents_processing(self):
        stop = asyncio.Event()
        stop.set()
        sender = FakeSender()
        metrics = await PushDeliveryWorker(
            self.queue, sender, poll_seconds=0.1
        ).run_until_stopped(stop)
        self.assertEqual(metrics.claimed, 0)
        self.assertEqual(sender.calls, [])

    async def test_stop_during_sender_gracefully_completes(self):
        stop = asyncio.Event()
        started = asyncio.Event()
        finished = asyncio.Event()
        self.queue.enqueue(NODE)

        class StopDuringSend(FakeSender):
            async def send(self, subscription):
                started.set()
                stop.set()
                await asyncio.sleep(0)
                finished.set()
                return 201

        worker = PushDeliveryWorker(self.queue, StopDuringSend(), poll_seconds=0.1)
        metrics = await asyncio.wait_for(worker.run_until_stopped(stop), timeout=2)
        self.assertTrue(started.is_set())
        self.assertTrue(finished.is_set())
        self.assertEqual(metrics.claimed, 1)
        self.assertEqual(self.queue.stats().get('sent'), 1)

    async def test_database_error_retries_not_false_success(self):
        stop = asyncio.Event()
        sender = FakeSender()
        worker = PushDeliveryWorker(self.queue, sender, poll_seconds=0.1)
        orig = worker.run_one
        calls = 0

        async def fails_once():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise sqlite3.OperationalError('endpoint=SECRET-NEVER-LOG')
            stop.set()
            return await orig()
        worker.run_one = fails_once
        with self.assertLogs('push_worker', level='WARNING') as cap:
            stats = await asyncio.wait_for(worker.run_until_stopped(stop), timeout=3)
        self.assertEqual(stats.failed_cycles, 1)
        self.assertEqual(calls, 2)
        self.assertNotIn('SECRET-NEVER-LOG', '\n'.join(cap.output))

    async def test_exception_error_text_never_logged(self):
        stop = asyncio.Event()
        worker = PushDeliveryWorker(self.queue, FakeSender(), poll_seconds=0.1)

        async def fails():
            stop.set()
            raise RuntimeError('PRIVATE_ENDPOINT_SECRET')
        worker.run_one = fails
        with self.assertLogs('push_worker', level='ERROR') as cap:
            stats = await worker.run_until_stopped(stop)
        self.assertEqual(stats.failed_cycles, 1)
        self.assertNotIn('PRIVATE_ENDPOINT_SECRET', '\n'.join(cap.output))

    async def test_process_batch_is_called_with_one(self):
        worker = PushDeliveryWorker(self.queue, FakeSender())
        with patch('push_worker.process_batch', new_callable=AsyncMock, return_value=1) as mocked:
            await worker.run_one()
        self.assertEqual(mocked.await_args.kwargs['limit'], 1)

    async def test_delivery_sqlite_connection_closed(self):
        real_connect = sqlite3.connect
        closes = []

        class TrackingConnection(sqlite3.Connection):
            def close(self):
                closes.append(1)
                return super().close()

        def connect(*args, **kwargs):
            return real_connect(*args, factory=TrackingConnection, **kwargs)

        with patch('push_delivery.sqlite3.connect', side_effect=connect):
            self.queue.stats()
            self.queue.get_subscription(NODE)
        self.assertEqual(len(closes), 2)

    async def test_core_sqlite_connection_closed(self):
        from push_core import RegistrationStore
        real_connect = sqlite3.connect
        closes = []

        class TrackingConnection(sqlite3.Connection):
            def close(self):
                closes.append(1)
                return super().close()

        def connect(*args, **kwargs):
            return real_connect(*args, factory=TrackingConnection, **kwargs)

        store = RegistrationStore(self.db, {'fcm.googleapis.com'}, allowed_domains={'example.org', 'example.net', 'example.test'})
        with patch('push_core.sqlite3.connect', side_effect=connect):
            self.assertIsNone(store.authorized_subscription(NODE, 'wrong.example', 'secret'))
        self.assertEqual(len(closes), 1)

    async def test_no_network_entrypoint_in_module(self):
        import push_worker
        self.assertFalse(hasattr(push_worker, 'main'))
        self.assertFalse(hasattr(push_worker, 'start_service'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
