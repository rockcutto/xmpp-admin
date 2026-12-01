"""Fresh-install and 0.9.5 contract regressions, entirely offline."""
from contextlib import closing
import base64
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from push_core import RegistrationError, RegistrationStore
from push_delivery import DeliveryQueue, WAKEUP_PAYLOAD
from push_init import initialize
from push_preflight import _check_vapid
from push_protocol import DATA_FORM, PUBSUB, PUBSUB_OPTS, PUSH, REG, process_iq
import push_run

NS = 'jabber:component:accept'
COMPONENT = 'push.example.org'

def q(ns, name):
    return '{%s}%s' % (ns, name)


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


class PublicPackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.state.chmod(0o700)
        initialize(self.state)
        self.store = RegistrationStore(self.state / 'push.db', {'fcm.googleapis.com'},
                                       allowed_domains={'example.org'})
        key = ec.generate_private_key(ec.SECP256R1()).public_key()
        self.public = b64(key.public_bytes(serialization.Encoding.X962,
                                          serialization.PublicFormat.UncompressedPoint))
        self.auth = b64(b'a' * 16)
        self.endpoint = 'https://fcm.googleapis.com/fcm/send/test-only'

    def register(self, endpoint=None):
        return self.store.register(app_package='com.librespan', account_jid='alice@example.org',
                                   endpoint=endpoint or self.endpoint, p256dh=self.public,
                                   auth_secret=self.auth)

    def iq(self, sender, payload):
        iq = ET.Element(q(NS, 'iq'), {'type':'set', 'from':sender, 'to':COMPONENT, 'id':'test'})
        iq.append(payload)
        return process_iq(ET.tostring(iq), self.store, COMPONENT)

    def test_fresh_database_and_vapid(self):
        _check_vapid(self.state / 'vapid_private.pem', self.state / 'vapid_public.key', os.getuid())
        for p in self.state.iterdir():
            self.assertEqual(p.stat().st_mode & 0o077, 0)
        with closing(sqlite3.connect(self.state / 'push.db')) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(db.execute('SELECT value FROM schema_meta').fetchone(), ('1',))
        self.assertEqual(DeliveryQueue(self.state/'push.db').stats(), {})

    def test_fresh_init_never_overwrites(self):
        before = {p.name:p.read_bytes() for p in self.state.iterdir()}
        with self.assertRaises(FileExistsError):
            initialize(self.state)
        self.assertEqual(before, {p.name:p.read_bytes() for p in self.state.iterdir()})

    def test_endpoint_revocation_is_owner_scoped_and_idempotent(self):
        reg = self.register()
        command = ET.Element(q(REG,'unregister'), {'app':'com.librespan','endpoint':self.endpoint})
        for sender in ['bob@example.org/phone','alice@example.org/phone','alice@example.org/phone']:
            resp = ET.fromstring(self.iq(sender, command).response)
            self.assertEqual(resp.get('type'),'result')
            self.assertIsNotNone(resp.find(q(REG,'unregistered')))
            active = self.store.authorized_subscription(reg.node,'example.org',reg.secret)
            if sender.startswith('bob@'):
                self.assertIsNotNone(active)
            else:
                self.assertIsNone(active)
        new = self.register()
        self.assertNotEqual(new.node, reg.node)
        self.assertNotEqual(new.secret, reg.secret)

    def test_hidden_form_type_is_accepted_only_for_form_type(self):
        reg = self.register()
        pubsub = ET.Element(q(PUBSUB,'pubsub'))
        publish = ET.SubElement(pubsub,q(PUBSUB,'publish'),{'node':reg.node})
        item = ET.SubElement(publish,q(PUBSUB,'item'))
        ET.SubElement(item,q(PUSH,'notification'))
        opts = ET.SubElement(pubsub,q(PUBSUB,'publish-options'))
        form = ET.SubElement(opts,q(DATA_FORM,'x'),{'type':'submit'})
        hidden = ET.SubElement(form,q(DATA_FORM,'field'),{'var':'FORM_TYPE','type':'hidden'})
        ET.SubElement(hidden,q(DATA_FORM,'value')).text = PUBSUB_OPTS
        secret = ET.SubElement(form,q(DATA_FORM,'field'),{'var':'secret'})
        ET.SubElement(secret,q(DATA_FORM,'value')).text = reg.secret
        self.assertIsNotNone(self.iq('example.org',pubsub).wakeup)
        secret.set('type','hidden')
        self.assertIsNone(self.iq('example.org',pubsub).wakeup)

    def test_active_registration_limit_and_renewal(self):
        old = self.register()
        for i in range(15):
            self.register(self.endpoint + str(i))
        self.assertEqual(self.register(),old)
        with self.assertRaises(RegistrationError):
            self.register(self.endpoint+'overflow')

    def test_domain_allowlist_applies_to_store(self):
        with self.assertRaises(RegistrationError):
            self.store.register(app_package='com.librespan',account_jid='alice@unlisted.example',
                                endpoint=self.endpoint,p256dh=self.public,auth_secret=self.auth)

    def test_wakeup_wire_payload(self):
        self.assertEqual(WAKEUP_PAYLOAD.encode('utf-8'), b'{"type":"wakeup","v":1}')

    def test_config_has_no_implicit_domains(self):
        cfg = {'LPUSH_JID':'push.example.org','LPUSH_SECRET':'f'*64,
               'LPUSH_VAPID_SUBJECT':'https://example.org','LPUSH_ENDPOINT_HOSTS':'fcm.googleapis.com'}
        with patch.object(push_run,'STATE',self.state), patch.dict(os.environ,cfg,clear=True):
            with self.assertRaises(push_run.ConfigError):
                push_run.load_config()
            os.environ['LPUSH_ACCOUNT_DOMAINS']='example.org'
            self.assertEqual(push_run.load_config().allowed_domains, frozenset({'example.org'}))


if __name__ == '__main__':
    unittest.main()
