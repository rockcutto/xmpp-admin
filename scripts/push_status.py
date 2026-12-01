#!/usr/bin/env python3
"""Export only aggregate, nonsecret Push status for XMPP Admin. No HTTP server."""
import argparse
import base64
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time

DB = Path('/var/lib/librespan-push/push.db')
ENV = Path('/etc/librespan-push.env')
KEY = Path('/var/lib/librespan-push/vapid_public.key')
OUT = Path('/var/lib/librespan-push-status/status.json')


def snapshot(db_path, env_path, key_path, active='unknown', now=None):
    now = int(time.time()) if now is None else now
    result = {'version': 1, 'generated_at': now, 'service': active, 'available': False}
    try:
        jid = [s[10:] for s in env_path.read_text().splitlines() if s.startswith('LPUSH_JID=')]
        if len(jid) != 1 or not re.fullmatch(r'[a-z0-9.-]{3,253}', jid[0]) or '.' not in jid[0]:
            return result
        key = key_path.read_text().strip()
        if not re.fullmatch(r'[A-Za-z0-9_-]{87}', key):
            return result
        raw = base64.urlsafe_b64decode(key + '=')
        if len(raw) != 65 or raw[0] != 4:
            return result
        # mode=ro avoids accidentally creating a database; query_only prevents writes.
        with closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            if db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone() != ('1',):
                return result
            registered = db.execute('SELECT COUNT(*) FROM registrations WHERE disabled_at IS NULL').fetchone()[0]
            rows = dict(db.execute('SELECT status, COUNT(*) FROM delivery_queue GROUP BY status'))
        result.update(available=True, jid=jid[0], vapid_public_key=key, active_subscriptions=registered,
                      queued=rows.get('pending', 0) + rows.get('sending', 0),
                      sent_retained=rows.get('sent', 0), failed_retained=rows.get('failed', 0),
                      expired_retained=rows.get('expired', 0), gone_retained=rows.get('gone', 0))
    except (OSError, ValueError, sqlite3.Error):
        # No SQL text, paths, endpoints, keys or exception strings in public status.
        pass
    return result


def write_status(out, data):
    with tempfile.NamedTemporaryFile(mode='w', dir=out.parent, prefix='.status-', delete=False) as f:
        p = Path(f.name)
        try:
            os.fchmod(f.fileno(), 0o640)
            json.dump(data, f, separators=(',', ':'), sort_keys=True)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
            os.replace(p, out)
        finally:
            if p.exists():
                p.unlink()


def main():
    # No configurable paths in the installed service.
    argparse.ArgumentParser(description=__doc__).parse_args()
    if os.geteuid() == 0:
        raise SystemExit('Run as librespan-push, not root')
    try:
        p = subprocess.run(['systemctl', 'is-active', 'librespan-push.service'],
                           text=True, capture_output=True, timeout=3, check=False)
        active = p.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        active = 'unknown'
    if active not in ('active', 'inactive', 'failed', 'activating', 'deactivating'):
        active = 'unknown'
    write_status(OUT, snapshot(DB, ENV, KEY, active))


if __name__ == '__main__':
    main()
