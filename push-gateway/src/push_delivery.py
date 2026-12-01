"""Durable wakeup queue and hardened Web Push sender for the LibreSpan gateway.

This module is intentionally not a network listener or XMPP component. It is an
offline-testable delivery layer. It stores only node references and generic
wakeup events; message bodies are never persisted or forwarded.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
from contextlib import contextmanager
import json
import socket
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

WAKEUP_PAYLOAD = json.dumps({"type": "wakeup", "v": 1}, separators=(",", ":"))
ACTIVE_STATUSES = ("pending", "sending")
TERMINAL_STATUSES = ("sent", "gone", "failed", "expired")


class DeliveryError(RuntimeError):
    pass


class QueueFull(DeliveryError):
    pass


@dataclass(frozen=True)
class DeliveryJob:
    job_id: int
    node: str
    attempts: int
    expires_at: int


class DeliveryQueue:
    """SQLite-backed bounded queue. Call initialize() explicitly to migrate."""

    def __init__(self, db_path: str | Path, *, max_pending: int = 10000,
                 max_pending_per_node: int = 50, max_per_minute: int = 60,
                 dedupe_seconds: int = 5, queue_ttl: int = 300,
                 max_attempts: int = 6):
        self.path = Path(db_path)
        self.max_pending = max_pending
        self.max_pending_per_node = max_pending_per_node
        self.max_per_minute = max_per_minute
        self.dedupe_seconds = dedupe_seconds
        self.queue_ttl = queue_ttl
        self.max_attempts = max_attempts
        if not self.path.is_file():
            raise DeliveryError("Registration database does not exist")

    @contextmanager
    def _connect(self):
        """Match sqlite3 transaction semantics and always close the descriptor.

        sqlite3.Connection.__exit__ commits or rolls back, but does NOT close
        the connection. An indefinitely running Web Push worker must close it.
        """
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("PRAGMA busy_timeout=5000")
            with db:
                yield db
        finally:
            db.close()

    def initialize(self) -> None:
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS delivery_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    node TEXT NOT NULL,
                    dedupe_slot INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending','sending','sent','gone','failed','expired')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at INTEGER NOT NULL,
                    lease_until INTEGER,
                    last_http_status INTEGER,
                    last_error_class TEXT,
                    UNIQUE(node, dedupe_slot)
                );
                CREATE INDEX IF NOT EXISTS idx_delivery_due
                    ON delivery_queue(status, next_attempt_at, created_at);
                CREATE INDEX IF NOT EXISTS idx_delivery_node_created
                    ON delivery_queue(node, created_at);
            """)

    def enqueue(self, node: str, *, now: int | None = None) -> bool:
        now = int(time.time() if now is None else now)
        if not isinstance(node, str) or not 16 <= len(node) <= 200:
            raise DeliveryError("Invalid push node")
        slot = now // self.dedupe_seconds
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT 1 FROM registrations WHERE node=? AND disabled_at IS NULL", (node,)
            ).fetchone()
            if not active:
                raise DeliveryError("Unknown or disabled push node")
            global_count = db.execute(
                "SELECT COUNT(*) FROM delivery_queue WHERE status IN ('pending','sending')"
            ).fetchone()[0]
            node_count = db.execute(
                "SELECT COUNT(*) FROM delivery_queue WHERE node=? AND status IN ('pending','sending')",
                (node,),
            ).fetchone()[0]
            recent_count = db.execute(
                "SELECT COUNT(*) FROM delivery_queue WHERE node=? AND created_at>=?",
                (node, now - 60),
            ).fetchone()[0]
            if global_count >= self.max_pending or node_count >= self.max_pending_per_node:
                raise QueueFull("Push queue capacity reached")
            if recent_count >= self.max_per_minute:
                raise QueueFull("Push rate limit reached")
            cur = db.execute("""
                INSERT OR IGNORE INTO delivery_queue
                    (node,dedupe_slot,created_at,expires_at,status,next_attempt_at)
                VALUES (?,?,?,?, 'pending', ?)
            """, (node, slot, now, now + self.queue_ttl, now))
            return cur.rowcount == 1

    def claim_due(self, *, limit: int = 20, now: int | None = None,
                  lease_seconds: int = 30) -> list[DeliveryJob]:
        now = int(time.time() if now is None else now)
        limit = max(1, min(int(limit), 100))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                UPDATE delivery_queue SET status='expired', lease_until=NULL
                WHERE status IN ('pending','sending') AND expires_at<=?
            """, (now,))
            db.execute("""
                UPDATE delivery_queue SET status='pending', lease_until=NULL
                WHERE status='sending' AND lease_until IS NOT NULL AND lease_until<=?
                  AND expires_at>?
            """, (now, now))
            rows = db.execute("""
                SELECT id,node,attempts,expires_at FROM delivery_queue
                WHERE status='pending' AND next_attempt_at<=? AND expires_at>?
                ORDER BY created_at,id LIMIT ?
            """, (now, now, limit)).fetchall()
            jobs: list[DeliveryJob] = []
            for job_id, node, attempts, expires_at in rows:
                db.execute("""
                    UPDATE delivery_queue SET status='sending', attempts=attempts+1,
                        lease_until=? WHERE id=? AND status='pending'
                """, (now + lease_seconds, job_id))
                jobs.append(DeliveryJob(job_id, node, attempts + 1, expires_at))
            return jobs

    def get_subscription(self, node: str) -> dict | None:
        with self._connect() as db:
            row = db.execute("""
                SELECT endpoint,p256dh,auth_secret FROM registrations
                WHERE node=? AND disabled_at IS NULL
            """, (node,)).fetchone()
        if not row:
            return None
        return {"endpoint": row[0], "keys": {"p256dh": row[1], "auth": row[2]}}

    def complete(self, job_id: int, outcome: str, *, now: int | None = None,
                 http_status: int | None = None, error_class: str | None = None) -> None:
        now = int(time.time() if now is None else now)
        if outcome not in ("sent", "gone", "permanent", "transient"):
            raise DeliveryError("Invalid delivery outcome")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT node,attempts,expires_at FROM delivery_queue WHERE id=? AND status='sending'",
                (job_id,),
            ).fetchone()
            if not row:
                return
            node, attempts, expires_at = row
            if outcome == "sent":
                status, next_at = "sent", now
            elif outcome == "gone":
                status, next_at = "gone", now
                db.execute("UPDATE registrations SET disabled_at=?,updated_at=? WHERE node=? AND disabled_at IS NULL",
                           (now, now, node))
            elif outcome == "permanent":
                status, next_at = "failed", now
            elif attempts >= self.max_attempts or expires_at <= now:
                status, next_at = "failed", now
            else:
                status = "pending"
                delay = min(5 * (2 ** max(0, attempts - 1)), 300)
                next_at = now + delay
            db.execute("""
                UPDATE delivery_queue SET status=?,next_attempt_at=?,lease_until=NULL,
                    last_http_status=?,last_error_class=? WHERE id=?
            """, (status, next_at, http_status, error_class, job_id))

    def prune(self, *, now: int | None = None, retention_seconds: int = 7 * 86400) -> int:
        now = int(time.time() if now is None else now)
        with self._connect() as db:
            cur = db.execute("""
                DELETE FROM delivery_queue
                WHERE status IN ('sent','gone','failed','expired') AND created_at<?
            """, (now - retention_seconds,))
            return cur.rowcount

    def stats(self) -> dict[str, int]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT status,COUNT(*) FROM delivery_queue GROUP BY status"
            ).fetchall()
        return {status: count for status, count in rows}


class PublicOnlyResolver:
    """aiohttp resolver rejecting private, loopback, link-local and reserved IPs."""
    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        loop = asyncio.get_running_loop()
        records = await loop.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM)
        result = []
        seen = set()
        for fam, _socktype, proto, _canonname, sockaddr in records:
            ip_text = sockaddr[0]
            ip = ipaddress.ip_address(ip_text.split("%", 1)[0])
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise OSError("Push endpoint resolved to a non-public IP")
            key = (fam, ip_text, port)
            if key in seen:
                continue
            seen.add(key)
            result.append({
                "hostname": host, "host": ip_text, "port": port,
                "family": fam, "proto": proto, "flags": 0,
            })
        if not result:
            raise OSError("Push endpoint has no public DNS addresses")
        return result

    async def close(self):
        return None


class NoRedirectSession:
    """Small adapter for pywebpush: force redirects off on every POST."""
    def __init__(self, session):
        self._session = session

    async def post(self, url, **kwargs):
        kwargs["allow_redirects"] = False
        return await self._session.post(url, **kwargs)


class WebPushSender:
    def __init__(self, *, private_key_path: str | Path, vapid_subject: str,
                 allowed_hosts: set[str] | frozenset[str], ttl: int = 300,
                 timeout_seconds: int = 12):
        self.private_key_path = str(private_key_path)
        self.vapid_subject = vapid_subject
        self.allowed_hosts = frozenset(h.lower().rstrip(".") for h in allowed_hosts)
        self.ttl = max(30, min(int(ttl), 3600))
        self.timeout_seconds = max(3, min(int(timeout_seconds), 30))
        if not self.allowed_hosts:
            raise DeliveryError("Web Push endpoint allowlist is empty")

    def validate_endpoint(self, endpoint: str) -> str:
        if (not isinstance(endpoint, str) or not endpoint or len(endpoint) > 1000
                or any(ord(c) < 32 or ord(c) == 127 for c in endpoint)):
            raise DeliveryError("Invalid Web Push endpoint")
        try:
            parsed = urlsplit(endpoint)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            is_ip = False
            try:
                host = (urlsplit(endpoint).hostname or "").lower().rstrip(".")
                port = urlsplit(endpoint).port
            except ValueError as exc:
                raise DeliveryError("Malformed Web Push endpoint") from exc
        if (urlsplit(endpoint).scheme != "https" or not host or is_ip
                or host not in self.allowed_hosts or port not in (None, 443)
                or urlsplit(endpoint).username or urlsplit(endpoint).password
                or urlsplit(endpoint).fragment or "\\" in endpoint
                or endpoint.strip() != endpoint):
            raise DeliveryError("Web Push endpoint is not allowed")
        return endpoint

    async def send(self, subscription: dict) -> int:
        endpoint = self.validate_endpoint(subscription.get("endpoint"))
        # Imports are delayed so offline queue tests do not require HTTP startup.
        import aiohttp
        from pywebpush import WebPushException, webpush_async

        connector = aiohttp.TCPConnector(
            resolver=PublicOnlyResolver(), use_dns_cache=False,
            force_close=True, ssl=True,
        )
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        async with aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False
        ) as raw_session:
            session = NoRedirectSession(raw_session)
            try:
                response = await webpush_async(
                    subscription_info=subscription,
                    data=WAKEUP_PAYLOAD,
                    vapid_private_key=self.private_key_path,
                    vapid_claims={"sub": self.vapid_subject},
                    content_encoding="aes128gcm",
                    ttl=self.ttl,
                    timeout=self.timeout_seconds,
                    aiohttp_session=session,
                )
                status = int(response.status)
                log.info("WEBPUSH_RESULT outcome=%s http=%d", "accepted" if 200 <= status < 300 else "non2xx", status)
                return status
            except WebPushException as exc:
                response = getattr(exc, "response", None)
                status = getattr(exc, "status_code", None)
                if status is None and response is not None:
                    status = getattr(response, "status", None)
                if isinstance(status, int) and 100 <= status <= 599:
                    log.info("WEBPUSH_RESULT outcome=exception http=%d", status)
                    return status
                log.info("WEBPUSH_RESULT outcome=exception http=unknown")
                raise
            except Exception:
                log.info("WEBPUSH_RESULT outcome=exception http=unknown")
                raise


async def process_batch(queue: DeliveryQueue, sender: WebPushSender, *,
                        limit: int = 20, now: int | None = None) -> int:
    """Process one bounded batch. Caller owns scheduling and process lifetime."""
    jobs = queue.claim_due(limit=limit, now=now)
    for job in jobs:
        subscription = queue.get_subscription(job.node)
        if subscription is None:
            queue.complete(job.job_id, "permanent", now=now, error_class="registration_missing")
            continue
        try:
            status = await sender.send(subscription)
        except Exception as exc:  # never log exception text; it may contain endpoint data
            status = getattr(getattr(exc, "response", None), "status", None)
            if status is None:
                status = getattr(exc, "status_code", None)
            if status in (404, 410):
                outcome = "gone"
            elif status in (401, 403) or (status is not None and 300 <= status < 500 and status != 429):
                outcome = "permanent"
            else:
                outcome = "transient"
            queue.complete(job.job_id, outcome, now=now, http_status=status,
                           error_class=type(exc).__name__)
            continue
        if 200 <= status < 300:
            outcome = "sent"
        elif status in (404, 410):
            outcome = "gone"
        elif status == 429 or status >= 500:
            outcome = "transient"
        else:
            outcome = "permanent"
        queue.complete(job.job_id, outcome, now=now, http_status=status)
    return len(jobs)
