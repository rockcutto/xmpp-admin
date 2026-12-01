import base64
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))
import push_status as s


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.dir=Path(self.tmp.name); self.db=self.dir/'push.db'; self.env=self.dir/'push.env'; self.key=self.dir/'public.key'
        self.env.write_text('LPUSH_JID=push.example.org\nLPUSH_SECRET=private-component-secret\n')
        self.key.write_text(base64.urlsafe_b64encode(b'\x04'+bytes(64)).decode().rstrip('=')+'\n')
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript('''CREATE TABLE schema_meta(key,value); INSERT INTO schema_meta VALUES('schema_version','1');
                CREATE TABLE registrations(disabled_at,endpoint); INSERT INTO registrations VALUES(NULL,'https://secret-endpoint'),(123,'private-other');
                CREATE TABLE delivery_queue(status,node); INSERT INTO delivery_queue VALUES('pending','secret-node'),('sending','secret-node'),('sent','secret-node'),('failed','secret-node');''')

    def test_counts_no_secrets_and_no_db_writes(self):
        before=self.db.read_bytes()
        status=s.snapshot(self.db,self.env,self.key,'active',1234)
        self.assertTrue(status['available']); self.assertEqual(status['active_subscriptions'],1); self.assertEqual(status['queued'],2); self.assertEqual(status['sent_retained'],1)
        self.assertEqual(status['failed_retained'],1); self.assertEqual(status['generated_at'],1234)
        raw=json.dumps(status)
        for secret in ('private-component-secret','secret-endpoint','secret-node','private-other'):
            self.assertNotIn(secret,raw)
        self.assertEqual(before,self.db.read_bytes())

    def test_missing_database_does_not_create_it(self):
        db=self.dir/'missing.db'; status=s.snapshot(db,self.env,self.key)
        self.assertFalse(status['available']); self.assertFalse(db.exists())

    def test_schema_mismatch_and_invalid_key(self):
        with closing(sqlite3.connect(self.db)) as db, db: db.execute("UPDATE schema_meta SET value='2'")
        self.assertFalse(s.snapshot(self.db,self.env,self.key)['available'])
        self.key.write_text('invalid-private-value')
        self.assertFalse(s.snapshot(self.db,self.env,self.key)['available'])

    def test_atomic_status_permissions(self):
        p=self.dir/'status.json'; s.write_status(p,{'available':False}); s.write_status(p,{'available':True})
        self.assertEqual(json.loads(p.read_text()),{'available':True}); self.assertEqual(p.stat().st_mode & 0o777,0o640)
        self.assertEqual(list(self.dir.glob('.status-*')),[])


if __name__=='__main__': unittest.main()
