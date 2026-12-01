"""Initialize a NEW gateway state directory. Never migrate or replace live data."""
from __future__ import annotations

import argparse
import base64
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from push_delivery import DeliveryQueue

REGISTRATION_SCHEMA = """
CREATE TABLE registrations (
    node TEXT PRIMARY KEY NOT NULL,
    app_package TEXT NOT NULL,
    account_jid TEXT NOT NULL,
    publisher_domain TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    p256dh TEXT NOT NULL,
    auth_secret TEXT NOT NULL,
    publish_secret TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
    updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
    disabled_at INTEGER,
    last_success_at INTEGER,
    failure_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(app_package, account_jid, endpoint)
);
CREATE INDEX idx_registrations_account ON registrations(account_jid, disabled_at);
CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO schema_meta VALUES ('schema_version', '1');
"""


def initialize(state: Path) -> None:
    if state.is_symlink() or not state.is_dir():
        raise ValueError('State directory must be a real directory')
    info = state.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('State directory must be owned by the invoking user, mode 0700')
    if any(state.iterdir()):
        raise FileExistsError('Refusing to initialize a nonempty state directory')
    old_umask = os.umask(0o077)
    try:
        key = ec.generate_private_key(ec.SECP256R1())
        with (state / 'vapid_private.pem').open('xb') as f:
            f.write(key.private_bytes(serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        point = key.public_key().public_bytes(serialization.Encoding.X962,
                                              serialization.PublicFormat.UncompressedPoint)
        with (state / 'vapid_public.key').open('xb') as f:
            f.write(base64.urlsafe_b64encode(point).rstrip(b'=') + b'\n')
        path = state / 'push.db'
        # Reserve the filename exclusively before opening SQLite.
        with path.open('xb'):
            pass
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(REGISTRATION_SCHEMA)
        DeliveryQueue(path).initialize()
        with closing(sqlite3.connect(path)) as db:
            if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                raise RuntimeError('Database integrity check failed')
    finally:
        os.umask(old_umask)


def main() -> None:
    p = argparse.ArgumentParser(description='Create fresh gateway SQLite and VAPID files')
    p.add_argument('--state-dir', type=Path, default=Path('/var/lib/librespan-push'))
    args = p.parse_args()
    if os.getuid() == 0:
        p.error('Run as dedicated service account, not root')
    initialize(args.state_dir)
    print('Fresh SQLite and VAPID state initialized; private key not displayed.')


if __name__ == '__main__':
    main()
