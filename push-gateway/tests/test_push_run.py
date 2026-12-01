import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import push_run


class TestRunner(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        (self.dir / 'push.db').write_bytes(b'db-placeholder')
        (self.dir / 'vapid_private.pem').write_bytes(b'key-placeholder')
        self.old_state = push_run.STATE
        push_run.STATE = self.dir
        self.addCleanup(lambda: setattr(push_run, 'STATE', self.old_state))
        self.defaults = {
            'LPUSH_JID': 'push.example.org',
            'LPUSH_SECRET': 'x' * 48,
            'LPUSH_HOST': '127.0.0.1',
            'LPUSH_PORT': '5347',
            'LPUSH_VAPID_SUBJECT': 'https://example.org',
            'LPUSH_ACCOUNT_DOMAINS': 'example.org',
            'LPUSH_ENDPOINT_HOSTS': 'fcm.googleapis.com,ntfy.sh',
        }

    def test_load_config_valid(self):
        with patch.dict(os.environ, self.defaults, clear=True):
            c = push_run.load_config()
            self.assertEqual(c.jid, 'push.example.org')
            self.assertEqual(c.port, 5347)
            self.assertIn('ntfy.sh', c.allowed_hosts)

    def test_missing_secret_fail_closed(self):
        invalid = {**self.defaults, 'LPUSH_SECRET': ''}
        with patch.dict(os.environ, invalid, clear=True):
            with self.assertRaises(push_run.ConfigError):
                push_run.load_config()

    def test_wrong_component_host_fail_closed(self):
        invalid = {**self.defaults, 'LPUSH_HOST': '192.0.2.10'}
        with patch.dict(os.environ, invalid, clear=True):
            with self.assertRaises(push_run.ConfigError):
                push_run.load_config()

    def test_wrong_component_jid_fail_closed(self):
        invalid = {**self.defaults, 'LPUSH_JID': 'example.org'}
        with patch.dict(os.environ, invalid, clear=True):
            with self.assertRaises(push_run.ConfigError):
                push_run.load_config()

    def test_bad_allowed_host_fail_closed(self):
        invalid = {**self.defaults, 'LPUSH_ENDPOINT_HOSTS': 'localhost,127.0.0.1'}
        with patch.dict(os.environ, invalid, clear=True):
            with self.assertRaises(push_run.ConfigError):
                push_run.load_config()

    def test_no_network_by_check_config(self):
        with patch.dict(os.environ, self.defaults, clear=True), \
                patch.object(push_run, 'create_runtime', return_value=(object(), object())) as create, \
                patch.object(push_run.asyncio, 'run', side_effect=AssertionError('network attempted')):
            result = push_run.main(['--check-config'])
            self.assertEqual(result, 0)
            create.assert_called_once()


if __name__ == '__main__':
    unittest.main()
