"""Supervised, single-flight delivery worker for LibreSpan Web Push.

Worker library: no CLI, network listener, credential
loader, service unit, or implicit connection to the production XMPP server.

Design: process exactly ONE durable job per cycle. The v0.3 DeliveryQueue
uses a fixed 30-second lease and process_batch sends jobs sequentially. A
larger claim size could lease jobs before they are sent and allow another
worker to reclaim those leases. Do not change SINGLE_FLIGHT without also
redesigning lease renewal and in-flight ownership.

A successful XMPP IQ in the other module means 'durably queued', never
'delivered to Android'. Delivery status here is an HTTP attempt status only.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import closing
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from push_delivery import DeliveryError, DeliveryQueue, process_batch

log = logging.getLogger(__name__)

SINGLE_FLIGHT = 1
# v0.3 uses a 30-second fixed lease. Keep the HTTP timeout below the lease.
MAX_HTTP_TIMEOUT_SECONDS = 20


class WorkerConfigurationError(ValueError):
    """Unsupported or unsafe worker runtime configuration."""


@dataclass(frozen=True)
class WorkerMetrics:
    """Safe, non-identifying in-memory counters; not delivery guarantees."""
    cycles: int
    claimed: int
    failed_cycles: int
    pruned: int


class PushDeliveryWorker:
    def __init__(
        self,
        queue: DeliveryQueue,
        sender: Any,
        *,
        poll_seconds: float = 3.0,
        prune_seconds: float = 3600.0,
        retention_seconds: int = 7 * 86400,
        retry_sleep_max: float = 60.0,
    ) -> None:
        if not isinstance(queue, DeliveryQueue):
            raise WorkerConfigurationError("DeliveryQueue required")
        if not 0.1 <= poll_seconds <= 60:
            raise WorkerConfigurationError("poll_seconds must be 0.1..60")
        if not 60 <= prune_seconds <= 86400:
            raise WorkerConfigurationError("prune_seconds must be 60..86400")
        if not 3600 <= retention_seconds <= 30 * 86400:
            raise WorkerConfigurationError("retention_seconds must be 1h..30d")
        if not 1 <= retry_sleep_max <= 600:
            raise WorkerConfigurationError("retry_sleep_max must be 1..600")
        timeout = getattr(sender, "timeout_seconds", None)
        if timeout is not None and not 0 < timeout <= MAX_HTTP_TIMEOUT_SECONDS:
            raise WorkerConfigurationError(
                "HTTP sender timeout must be <=20s for 30s delivery lease"
            )
        if not callable(getattr(sender, "send", None)):
            raise WorkerConfigurationError("Sender must implement async send(subscription)")
        self.queue = queue
        self.sender = sender
        self.poll_seconds = float(poll_seconds)
        self.prune_seconds = float(prune_seconds)
        self.retention_seconds = int(retention_seconds)
        self.retry_sleep_max = float(retry_sleep_max)
        self._cycles = 0
        self._claimed = 0
        self._failed_cycles = 0
        self._pruned = 0

    def metrics(self) -> WorkerMetrics:
        return WorkerMetrics(
            cycles=self._cycles,
            claimed=self._claimed,
            failed_cycles=self._failed_cycles,
            pruned=self._pruned,
        )

    def validate_database(self) -> None:
        """Read-only schema check; NEVER migrates a production database."""
        # Force SQLite read-only mode; --check must never create or mutate DB.
        uri = self.queue.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            needed = {"registrations", "delivery_queue"}
            found = {
                name for (name,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('registrations', 'delivery_queue')"
                ).fetchall()
            }
            if found != needed:
                raise WorkerConfigurationError("Delivery queue schema not initialized")
            # Validate minimum columns expected by v0.3 without changing data.
            regs = {row[1] for row in db.execute("PRAGMA table_info(registrations)")}
            jobs = {row[1] for row in db.execute("PRAGMA table_info(delivery_queue)")}
            if not {"node", "endpoint", "p256dh", "auth_secret", "disabled_at"} <= regs:
                raise WorkerConfigurationError("Registration schema incompatible")
            if not {"id", "node", "status", "next_attempt_at", "lease_until"} <= jobs:
                raise WorkerConfigurationError("Delivery schema incompatible")

    async def run_one(self) -> int:
        """Process at most one job, committing outcome before returning.

        Error is intentionally propagated; run_until_stopped does a bounded
        retry. Never treat database failure as a successful delivery.
        """
        count = await process_batch(self.queue, self.sender, limit=SINGLE_FLIGHT)
        self._cycles += 1
        self._claimed += count
        return count

    async def run_until_stopped(self, stop: asyncio.Event) -> WorkerMetrics:
        """Poll until stop is set. An in-flight send is not cancelled on stop.

        Set 'stop' via a shutdown signal handler in a *future* supervised runner.
        This module deliberately doesn't install handlers or start by itself.
        """
        if not isinstance(stop, asyncio.Event):
            raise WorkerConfigurationError("asyncio.Event required")
        self.validate_database()
        next_prune = time.monotonic() + self.prune_seconds
        failures = 0
        log.info("push worker entered poll loop")
        try:
            while not stop.is_set():
                try:
                    # Once per configured period, only terminal records are pruned.
                    if time.monotonic() >= next_prune:
                        self._pruned += self.queue.prune(
                            retention_seconds=self.retention_seconds
                        )
                        next_prune = time.monotonic() + self.prune_seconds
                    claimed = await self.run_one()
                    failures = 0
                    # Bound processing rate, while draining work faster than idle polls.
                    delay = 0.05 if claimed else self.poll_seconds
                except (sqlite3.Error, DeliveryError, OSError) as exc:
                    self._failed_cycles += 1
                    failures += 1
                    # Exception text may contain subscription endpoints or secrets.
                    log.warning("push worker cycle failed: %s", type(exc).__name__)
                    delay = min(self.retry_sleep_max, max(1.0, 2 ** min(failures - 1, 10)))
                except Exception as exc:
                    self._failed_cycles += 1
                    failures += 1
                    log.error("push worker unexpected cycle failure: %s", type(exc).__name__)
                    delay = min(self.retry_sleep_max, max(1.0, 2 ** min(failures - 1, 10)))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            log.info("push worker stopped")
        return self.metrics()
