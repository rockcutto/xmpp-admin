"""Runnable XEP-0114 + Web Push worker, extending LibreSpan Push v0.1-v0.6.

No servers or listeners are created by importing this module. Only systemd
invocation with --serve or an explicit --connect-once opens an XMPP connection.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger('librespan.push')
BASE = Path('/opt/librespan-push')
STATE = Path('/var/lib/librespan-push')


@dataclass(frozen=True)
class Config:
    jid: str
    secret: str
    host: str
    port: int
    allowed_hosts: frozenset[str]
    allowed_domains: frozenset[str]
    vapid_subject: str
    database: Path
    vapid_private: Path


class ConfigError(ValueError):
    pass


def _env(name: str, default: str = '') -> str:
    return os.environ.get(name, default).strip()


def load_config() -> Config:
    jid = _env('LPUSH_JID')
    secret = _env('LPUSH_SECRET')
    host = _env('LPUSH_HOST', '127.0.0.1')
    raw_port = _env('LPUSH_PORT', '5347')
    subject = _env('LPUSH_VAPID_SUBJECT')
    allowed_raw = _env('LPUSH_ENDPOINT_HOSTS', 'fcm.googleapis.com')
    domains = frozenset(p.strip().lower() for p in _env('LPUSH_ACCOUNT_DOMAINS').split(',') if p.strip())
    allowed = frozenset(part.strip().lower() for part in allowed_raw.split(',') if part.strip())
    def dns_name(value):
        labels = value.split('.')
        return (len(value) <= 253 and len(labels) >= 2 and any(c.isalpha() for c in value)
                and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                        for label in labels))
    if not dns_name(jid):
        raise ConfigError('component JID must be a lowercase DNS hostname')
    if not domains or len(domains) > 32 or any(not dns_name(d) for d in domains):
        raise ConfigError('explicit account domain allowlist required')
    if jid in domains:
        raise ConfigError('component JID must differ from account domains')
    if host not in ('127.0.0.1', '::1', 'localhost'):
        raise ConfigError('component connection must be loopback')
    if not secret or len(secret) < 32 or any(c.isspace() for c in secret):
        raise ConfigError('component secret must contain at least 32 nonspace characters')
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ConfigError('invalid component port') from exc
    if not 1 <= port <= 65535:
        raise ConfigError('invalid component port')
    if not (subject.startswith('https://') or subject.startswith('mailto:')) or any(c.isspace() for c in subject):
        raise ConfigError('VAPID subject must be HTTPS or mailto URI')
    if not allowed or len(allowed) > 12:
        raise ConfigError('endpoint allowlist missing or too large')
    if any(not dns_name(h) for h in allowed):
        raise ConfigError('invalid Web Push endpoint hostname')
    db = STATE / 'push.db'
    vapid = STATE / 'vapid_private.pem'
    if not db.is_file() or not vapid.is_file():
        raise ConfigError('missing registration DB or VAPID key')
    return Config(jid, secret, host, port, allowed, domains, subject, db, vapid)


def create_runtime(config: Config):
    # Imported only in explicit run mode, not during simple module tests.
    from push_core import RegistrationStore
    from push_delivery import DeliveryQueue, WebPushSender
    from push_gateway import GatewayBridge
    from push_component import LibreSpanPushComponent
    from push_worker import PushDeliveryWorker

    store = RegistrationStore(config.database, config.allowed_hosts, allowed_domains=config.allowed_domains)
    queue = DeliveryQueue(config.database)
    sender = WebPushSender(private_key_path=config.vapid_private,
                           vapid_subject=config.vapid_subject,
                           allowed_hosts=config.allowed_hosts,
                           timeout_seconds=12)
    worker = PushDeliveryWorker(queue, sender, poll_seconds=3)
    worker.validate_database()  # Read-only check. Never silently migrate.
    bridge = GatewayBridge(store, queue, config.jid)
    component = LibreSpanPushComponent(
        jid=config.jid, secret=config.secret, host=config.host,
        port=config.port, bridge=bridge,
    )
    return component, worker


async def run(config: Config, *, connect_once: bool, timeout: float) -> int:
    component, worker = create_runtime(config)
    stop = asyncio.Event()
    ready = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signo in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signo, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    component.add_event_handler('session_start', lambda _event: ready.set())

    # Slixmpp connect() schedules connection work on the active event loop.
    component.connect()
    log.info('Connecting to XMPP component router at %s:%d', config.host, config.port)
    worker_task = None
    try:
        if connect_once:
            try:
                await asyncio.wait_for(ready.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                log.error('XMPP component authentication timeout (check listener/password)')
                return 2
            if not component._session_authenticated:
                log.error('XMPP session_start received but component not authenticated')
                return 3
            print('XMPP COMPONENT AUTHENTICATED: OK', flush=True)
            return 0

        worker_task = asyncio.create_task(worker.run_until_stopped(stop))
        try:
            await asyncio.wait_for(ready.wait(), timeout=60)
        except asyncio.TimeoutError:
            log.error('XMPP component has not authenticated within 60 seconds')
            return 2
        log.info('XMPP component connected and worker running')
        # A long-disconnected component should be restarted by systemd rather
        # than leaving an unresponsive service marked healthy indefinitely.
        not_ready_since = None
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
            if worker_task.done():
                log.error("Push worker stopped unexpectedly")
                return 4
            if component._session_authenticated:
                not_ready_since = None
            else:
                not_ready_since = not_ready_since or time.monotonic()
                if time.monotonic() - not_ready_since > 90:
                    log.error('XMPP component disconnected for over 90 seconds')
                    return 3
        return 0
    finally:
        stop.set()
        if worker_task:
            try:
                await asyncio.wait_for(worker_task, timeout=30)
            except asyncio.TimeoutError:
                log.error('Worker did not stop within 30 seconds')
        try:
            component.disconnect(wait=1)
        except Exception:
            log.warning('XMPP component disconnect raised')


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='LibreSpan universal XMPP Push Gateway')
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument('--serve', action='store_true', help='connect and run Web Push worker')
    group.add_argument('--connect-once', action='store_true', help='live XEP-0114 authentication test')
    group.add_argument('--check-config', action='store_true', help='read-only validation')
    ap.add_argument('--timeout', type=float, default=30.0)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    # Never enable stanza-level debug logging in deployed installations.
    logging.getLogger('slixmpp').setLevel(logging.WARNING)
    logging.getLogger('pywebpush').setLevel(logging.WARNING)
    if args.timeout < 1 or args.timeout > 300:
        print('ERROR: timeout out of range', file=sys.stderr)
        return 2
    try:
        config = load_config()
        if args.check_config:
            component, worker = create_runtime(config)
            print('CONFIGURATION: OK')
            print('QUEUE: OK')
            print('NETWORK: NOT USED')
            return 0
        return asyncio.run(run(config, connect_once=args.connect_once, timeout=args.timeout))
    except (ConfigError, ValueError) as exc:
        # ConfigError messages never include passwords or device endpoints.
        print(f'CONFIGURATION ERROR: {exc}', file=sys.stderr)
        return 2
    except Exception as exc:
        # Never log exception strings: upstream may include sensitive URLs.
        log.error('Push Gateway startup failed: %s', type(exc).__name__)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
