import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import stack_setup as stack
import yaml


class StackTests(unittest.TestCase):
    def plan(self, *args):
        a = stack.parse_args(list(args))
        stack.validate(a)
        return a

    def test_domain_rejects_injection(self):
        for domain in ('example.org\nfoo: bar', 'bad..org', '127.0.0.1', 'Example.org', '-bad.org', 'a.org/evil', 'foo', 'a.org; id'):
            with self.subTest(domain=domain):
                self.assertFalse(stack.valid_domain(domain))
        self.assertTrue(stack.valid_domain('xn--e1afmkfd.xn--p1ai'))

    def test_plan_never_runs_commands(self):
        for argv in [['--ejabberd','new','--domain','example.org','--admin','--push'],
                     ['--ejabberd','existing','--domain','example.org','--push'],
                     ['--ejabberd','new','--domain','example.org']]:
            with self.subTest(argv=argv), mock.patch.object(stack,'run') as run, contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(0, stack.main(argv))
                run.assert_not_called()
                self.assertIn('Plan only', out.getvalue())

    def test_invalid_combinations(self):
        base = ['--ejabberd','existing','--domain','example.org']
        for more in ([], ['--push','--public'], ['--push','--push-jid','example.org'], ['--admin','--api','http://remote.test/api'], ['--admin','--api','https://user:pass@host.test/api']):
            with self.subTest(more=more):
                with self.assertRaises(stack.SetupError): self.plan(*base,*more)
        with self.assertRaises(stack.SetupError): self.plan('--ejabberd','new','--domain','example.org','--public')

    def test_default_config_is_local_and_minimal(self):
        y = yaml.safe_load(stack.render_config('example.org', False))
        self.assertEqual(y['hosts'], ['example.org'])
        self.assertEqual({l['port'] for l in y['listen']},{5222,5443})
        self.assertTrue(all(l['ip']=='127.0.0.1' for l in y['listen']))
        self.assertEqual(y['s2s_access'],'none')
        self.assertEqual(y['sql_type'],'sqlite')
        self.assertNotIn('mod_http_api',y['modules'])
        self.assertNotIn('mod_push',y['modules'])
        self.assertNotIn('mod_bosh',y['modules'])
        self.assertEqual(y['modules']['mod_mam']['db_type'],'sql')

    def test_full_config_public_private_boundaries(self):
        secret='a'*64
        y=yaml.safe_load(stack.render_config('example.org',True,secret,'push.example.org',True,True))
        listeners={l['port']:l for l in y['listen']}
        self.assertEqual({5222,5443,5269,5281,5347},set(listeners))
        self.assertTrue(listeners[5222]['starttls_required'])
        self.assertEqual(listeners[5281]['ip'],'127.0.0.1')
        self.assertEqual(listeners[5347]['ip'],'127.0.0.1')
        self.assertEqual(listeners[5347]['hosts']['push.example.org']['password'],secret)
        self.assertEqual(y['modules']['mod_register']['allow_modules'],['mod_invites'])
        self.assertFalse(y['modules']['mod_push']['include_body'])
        self.assertFalse(y['modules']['mod_push']['include_sender'])
        self.assertEqual(y['api_permissions']['XMPP Admin API']['what'],list(stack.COMMANDS))
        self.assertNotIn('*',y['api_permissions']['XMPP Admin API']['what'])
        self.assertIn({'deny':'xmpp_admin_api'},y['access_rules']['c2s'])
        self.assertEqual(y['s2s_use_starttls'],'required')
        view=stack.render_config('example.org',True,secret,'push.example.org',True,True,view=True)
        self.assertNotIn(secret,view)
        self.assertNotIn('password:',view)
        self.assertNotIn('key.pem',view)
        self.assertNotIn('5347',view)
        self.assertEqual(yaml.safe_load(view)['hosts'],['example.org'])

    def test_all_config_combinations_parse(self):
        for panel in (False,True):
            for push in (False,True):
                for public in (False,True):
                    for federation in (False,True) if public else (False,):
                        y=yaml.safe_load(stack.render_config('example.org',panel,'a'*64 if push else None,'push.example.org' if push else None,public,federation))
                        self.assertEqual(y['hosts'],['example.org'])
                        self.assertEqual('mod_push' in y['modules'],push)
                        self.assertEqual('mod_http_api' in y['modules'],panel)

    def test_package_pin(self):
        for arch in ('amd64','arm64'):
            name,url,digest=stack.deb_info(arch)
            self.assertEqual(name,f'ejabberd_26.09-1_{arch}.deb')
            self.assertTrue(url.startswith('https://github.com/processone/ejabberd/releases/download/26.09/'))
            self.assertRegex(digest,r'^[0-9a-f]{64}$')
        with self.assertRaises(stack.SetupError): stack.deb_info('i386')

    def test_secure_file_never_overwrites(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'private'
            stack.secure_file(path,'secret')
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            with self.assertRaises(FileExistsError): stack.secure_file(path,'replacement')
            self.assertEqual(path.read_text(),'secret')

    def test_existing_mode_never_changes_ejabberd(self):
        a=self.plan('--ejabberd','existing','--domain','example.org','--admin','--push')
        with mock.patch.object(stack,'install_admin') as admin, mock.patch.object(stack,'install_push',return_value=True) as push, mock.patch.object(stack,'install_status_exporter') as exporter, mock.patch.object(stack,'run') as run, contextlib.redirect_stdout(io.StringIO()):
            run.return_value.stdout='xmpp-admin'
            stack.existing_host(a)
            admin.assert_called_once_with(a)
            push.assert_called_once_with(a)
            exporter.assert_called_once()
            run.assert_called_once_with('id','-nG','xmpp-admin',capture=True,check=False)

    def test_existing_push_skips_without_reinitialization(self):
        a=self.plan('--ejabberd','existing','--domain','example.org','--push')
        with mock.patch.object(stack,'exists',return_value=True), mock.patch.object(stack,'run') as run, contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(stack.install_push(a)); run.assert_not_called()

    def test_partial_push_is_refused(self):
        a=self.plan('--ejabberd','existing','--domain','example.org','--push')
        with mock.patch.object(stack,'exists',side_effect=lambda p:p==stack.PUSH_ENV), mock.patch.object(stack,'run') as run:
            with self.assertRaises(stack.SetupError): stack.install_push(a)
            run.assert_not_called()


if __name__=='__main__': unittest.main()
