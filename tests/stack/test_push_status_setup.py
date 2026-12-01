import base64
from contextlib import ExitStack
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import stack_setup as stack
import push_status_setup as monitor


class MonitorTests(unittest.TestCase):
    def test_standalone_plan_never_touches_host(self):
        for args in (['--push-status'], ['--push-status', '--plan', '--lang', 'ru']):
            with mock.patch.object(monitor, 'apply') as apply, mock.patch.object(stack, 'run') as run, contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(stack.main(args), 0)
                apply.assert_not_called()
                run.assert_not_called()
                self.assertIn('Plan only', out.getvalue())

    def test_apply_dispatches_only_to_monitor(self):
        with mock.patch.object(monitor, 'apply') as apply, mock.patch.object(stack, 'preflight') as preflight, mock.patch.object(stack, 'existing_host') as existing, mock.patch.object(stack, 'new_host') as new, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(stack.main(['--push-status', '--apply']), 0)
            apply.assert_called_once_with(stack.ROOT)
            preflight.assert_not_called()
            existing.assert_not_called()
            new.assert_not_called()

    def test_monitor_rejects_install_options(self):
        for extra in (['--admin'], ['--push'], ['--ejabberd', 'new'], ['--ejabberd', 'existing'], ['--domain', 'example.org'], ['--public'], ['--doctor'], ['--api', 'http://localhost:5281/api']):
            with self.subTest(extra=extra), self.assertRaises(stack.SetupError):
                stack.validate(stack.parse_args(['--push-status'] + extra))

    def test_wizard_monitor_does_not_ask_for_install_settings(self):
        args = stack.parse_args(['--lang', 'ru'])
        with mock.patch('builtins.input', return_value='3') as inp, contextlib.redirect_stdout(io.StringIO()):
            stack.wizard(args)
        inp.assert_called_once()
        self.assertTrue(args.push_status)
        stack.validate(args)

    def test_local_probe_url(self):
        for listener, base, expected in (
            ('', '', 'http://127.0.0.1:8090'),
            ('127.0.0.1:8091', '/admin-panel/', 'http://127.0.0.1:8091/admin-panel'),
            (':8080', 'panel', 'http://127.0.0.1:8080/panel'),
            ('0.0.0.0:8090', '', 'http://127.0.0.1:8090'),
            ('[::]:8090', '/xmpp-admin', 'http://[::1]:8090/xmpp-admin'),
        ):
            self.assertEqual(monitor.probe_url(listener, base), expected)
        for listener, base in (('example.org:80', ''), ('127.0.0.1:bad', ''), ('user:pass@localhost:80', ''), ('localhost:80/path', ''), ('localhost:80', '/../other')):
            with self.subTest(listener=listener, base=base), self.assertRaises(monitor.MonitorError):
                monitor.probe_url(listener, base)

    def test_probe_requires_real_ok_response(self):
        for response in ('{"ok":false}', '{"ok":true,"other":1}', '<html>redirect</html>'):
            with mock.patch.object(monitor, 'run', return_value=subprocess.CompletedProcess([], 0, response, '')):
                self.assertFalse(monitor.probes('http://127.0.0.1:8090'))
        with mock.patch.object(monitor, 'run', return_value=subprocess.CompletedProcess([], 0, '{"ok":true}', '')) as run:
            self.assertTrue(monitor.probes('http://127.0.0.1:8090'))
            self.assertEqual(run.call_count, 2)

    def test_snapshot_validation_fails_closed(self):
        data = dict(version=1, available=True, service='active', generated_at=int(time.time()), jid='push.example.org', vapid_public_key=base64.urlsafe_b64encode(b'\x04' + bytes(64)).decode().rstrip('='), active_subscriptions=15, queued=0, sent_retained=1498, failed_retained=0, expired_retained=0, gone_retained=2)
        monitor.check_snapshot(data)
        for key, val in (('available', False), ('service', 'unknown'), ('version', 2), ('generated_at', 1), ('queued', -1), ('sent_retained', True), ('jid', 'bad!'), ('vapid_public_key', 'not-a-key'), ('extra', 'secret')):
            with self.subTest(key=key), self.assertRaises(monitor.MonitorError):
                monitor.check_snapshot(dict(data, **{key: val}))

    def test_existing_exporter_conflict_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'source'; target = Path(td) / 'target'
            source.write_text('expected'); target.write_text('custom')
            with mock.patch.object(monitor, 'secure_regular', return_value=True):
                with self.assertRaises(monitor.MonitorError):
                    monitor.check_exporter_files([(source, target)])
                self.assertEqual(target.read_text(), 'custom')
                target.write_text('expected')
                monitor.check_exporter_files([(source, target)])

    def test_attach_starts_timer_only_after_readable_snapshot(self):
        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, 'xmpp-admin', '')
        with mock.patch.object(monitor, 'run', side_effect=fake_run) as run, mock.patch.object(monitor, 'check_exporter_files'), mock.patch.object(monitor, 'status_as_panel', side_effect=monitor.MonitorError('unavailable')):
            with self.assertRaises(monitor.MonitorError):
                monitor.attach_exporter([])
        cmds = [c.args for c in run.call_args_list]
        self.assertIn(('systemctl', 'start', monitor.EXPORTER), cmds)
        self.assertNotIn(('systemctl', 'enable', '--now', monitor.TIMER), cmds)
        self.assertFalse(any('restart' in c for c in cmds))

    def run_locked(self, *, compatible=True, ready=True, attach=True):
        order = []
        def event(name, result=None, failure=False):
            def call(*args, **kwargs):
                order.append(name)
                if failure:
                    raise monitor.MonitorError(name + ' failed')
                return result
            return call
        with tempfile.TemporaryDirectory() as td, ExitStack() as mocks, contextlib.redirect_stdout(io.StringIO()):
            root = Path(td)
            env = root / 'admin.env'; env.touch()
            mocks.enter_context(mock.patch.object(monitor, 'ENV', env))
            for name, result in (('secure_regular', True), ('active', True), ('unit_value', 'librespan-push'), ('panel_pid', Path('/proc/1')), ('current_probe_url', 'http://127.0.0.1:8090')):
                mocks.enter_context(mock.patch.object(monitor, name, return_value=result))
            mocks.enter_context(mock.patch.object(monitor, 'probes', return_value=ready))
            mocks.enter_context(mock.patch.object(monitor, 'exporter_files', return_value=[(root / 'exporter', root / 'installed')]))
            mocks.enter_context(mock.patch.object(monitor, 'check_exporter_files', side_effect=event('check')))
            mocks.enter_context(mock.patch.object(monitor, 'compatible', side_effect=event('compatible', failure=not compatible)))
            mocks.enter_context(mock.patch.object(monitor, 'build', side_effect=event('build')))
            mocks.enter_context(mock.patch.object(monitor, 'attach_exporter', side_effect=event('attach', failure=not attach)))
            mocks.enter_context(mock.patch.object(monitor, 'upgrade_panel', side_effect=event('upgrade')))
            run = mocks.enter_context(mock.patch.object(monitor, 'run'))
            failed = False
            try:
                monitor.apply_locked(root)
            except monitor.MonitorError:
                failed = True
            run.assert_not_called()
        return failed, order

    def test_apply_preflight_before_build_or_mutation(self):
        self.assertEqual(self.run_locked(ready=False), (True, []))
        self.assertEqual(self.run_locked(compatible=False), (True, ['check', 'compatible']))

    def test_apply_does_not_replace_panel_if_exporter_fails(self):
        self.assertEqual(self.run_locked(attach=False), (True, ['check', 'compatible', 'build', 'check', 'attach']))

    def test_apply_successful_order(self):
        self.assertEqual(self.run_locked(), (False, ['check', 'compatible', 'build', 'check', 'attach', 'upgrade']))

    def upgrade(self, outcome, *, unchanged=False, already_loaded=True):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            binary = root / 'xmpp-admin'; binary.write_bytes(b'old'); binary.chmod(0o755)
            candidate = root / 'new'; candidate.write_bytes(b'old' if unchanged else b'new')
            backups = root / 'backups'; backups.mkdir()
            with mock.patch.object(monitor, 'BIN', binary), mock.patch.object(monitor, 'BACKUPS', backups), mock.patch.object(monitor, 'secure_regular', return_value=True), mock.patch.object(monitor, 'panel_pid'), mock.patch.object(monitor, 'probes', return_value=True), mock.patch.object(monitor, 'group_loaded', return_value=already_loaded), mock.patch.object(monitor, 'status_as_panel'), mock.patch.object(monitor, 'wait_panel', side_effect=outcome), mock.patch.object(monitor, 'run') as run, contextlib.redirect_stdout(io.StringIO()):
                failure = None
                try:
                    monitor.upgrade_panel(candidate, 'http://127.0.0.1:8090')
                except monitor.MonitorError as exc:
                    failure = str(exc)
                calls = [c.args for c in run.call_args_list]
                self.assertTrue(all(c == ('systemctl', 'restart', monitor.ADMIN) for c in calls))
                saved = list(backups.glob('*/xmpp-admin'))
                if saved:
                    self.assertEqual(saved[0].read_bytes(), b'old')
                return binary.read_bytes(), calls, failure, len(saved)

    def test_successful_upgrade(self):
        binary, calls, failure, backups = self.upgrade([True])
        self.assertEqual((binary, len(calls), failure, backups), (b'new', 1, None, 1))

    def test_failed_upgrade_restores_old_binary(self):
        binary, calls, failure, backups = self.upgrade([False, True])
        self.assertEqual((binary, len(calls), backups), (b'old', 2, 1))
        self.assertIn('rolled back successfully', failure)

    def test_unverified_rollback_is_reported(self):
        binary, calls, failure, backups = self.upgrade([False, False])
        self.assertEqual((binary, len(calls), backups), (b'old', 2, 1))
        self.assertIn('rollback could not be verified', failure)

    def test_idempotent_upgrade_no_restart(self):
        binary, calls, failure, backups = self.upgrade([], unchanged=True)
        self.assertEqual((binary, len(calls), failure, backups), (b'old', 0, None, 0))

    def test_same_binary_restarts_when_group_not_loaded(self):
        binary, calls, failure, backups = self.upgrade([True], unchanged=True, already_loaded=False)
        self.assertEqual((binary, len(calls), failure, backups), (b'old', 1, None, 1))


if __name__ == '__main__':
    unittest.main()
