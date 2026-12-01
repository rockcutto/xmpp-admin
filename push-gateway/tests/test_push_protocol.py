"""Offline protocol tests. No sockets, no live database, no network calls."""
import base64
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from push_core import RegistrationStore
from push_protocol import (
    DATA_FORM, PUBSUB, PUBSUB_OPTS, PUSH, REG, STANZA_ERR, ProtocolError,
    process_iq,
)

NS = 'jabber:component:accept'
COMPONENT = 'push.example.org'
SCHEMA = """
CREATE TABLE registrations (
 node TEXT PRIMARY KEY NOT NULL,
 app_package TEXT NOT NULL,
 account_jid TEXT NOT NULL,
 publisher_domain TEXT NOT NULL,
 endpoint TEXT NOT NULL,
 p256dh TEXT NOT NULL,
 auth_secret TEXT NOT NULL,
 publish_secret TEXT,
 created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
 updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
 disabled_at INTEGER,
 last_success_at INTEGER,
 failure_count INTEGER NOT NULL DEFAULT 0,
 UNIQUE(app_package, account_jid, endpoint)
);
"""


def q(ns, name):
    return f'{{{ns}}}{name}'


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip('=')


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / 'push.db'
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.executescript(SCHEMA)
        self.store = RegistrationStore(path, {'fcm.googleapis.com'}, allowed_domains={'example.org', 'example.net', 'example.test'})
        key = ec.generate_private_key(ec.SECP256R1()).public_key()
        pub = key.public_bytes(serialization.Encoding.X962,
                               serialization.PublicFormat.UncompressedPoint)
        self.p256dh = b64(pub)
        self.auth = b64(b'P' * 16)
        self.endpoint = 'https://fcm.googleapis.com/fcm/send/example-token'

    def iq(self, sender, child, iq_id='test-1', to=COMPONENT):
        iq = ET.Element(q(NS, 'iq'), {'type': 'set', 'from': sender,
                                     'to': to, 'id': iq_id})
        iq.append(child)
        return ET.tostring(iq, encoding='utf-8')

    def register_xml(self, sender='alice@example.net/LibreSpan', app='com.librespan',
                     endpoint=None):
        command = ET.Element(q(REG, 'register'), {'app': app})
        for key, value in (('endpoint', endpoint or self.endpoint),
                           ('p256dh', self.p256dh), ('auth', self.auth)):
            ET.SubElement(command, q(REG, key)).text = value
        return self.iq(sender, command)

    def register(self, sender='alice@example.net/LibreSpan', app='com.librespan',
                 endpoint=None):
        resp = process_iq(self.register_xml(sender, app, endpoint), self.store, COMPONENT)
        root = ET.fromstring(resp.response)
        self.assertEqual(root.get('type'), 'result', resp.response.decode())
        self.assertIsNone(resp.wakeup)
        child = root.find(q(REG, 'registered'))
        self.assertIsNotNone(child)
        return child.get('node'), child.get('secret')

    def publish_xml(self, node, secret, sender='example.net', notification=True, form=True,
                    iq_id='push-1'):
        pubsub = ET.Element(q(PUBSUB, 'pubsub'))
        publish = ET.SubElement(pubsub, q(PUBSUB, 'publish'), {'node': node})
        item = ET.SubElement(publish, q(PUBSUB, 'item'))
        if notification:
            ET.SubElement(item, q(PUSH, 'notification'))
        if form:
            options = ET.SubElement(pubsub, q(PUBSUB, 'publish-options'))
            x = ET.SubElement(options, q(DATA_FORM, 'x'), {'type': 'submit'})
            for name, value in (('FORM_TYPE', PUBSUB_OPTS), ('secret', secret)):
                field = ET.SubElement(x, q(DATA_FORM, 'field'), {'var': name})
                ET.SubElement(field, q(DATA_FORM, 'value')).text = value
        return self.iq(sender, pubsub, iq_id=iq_id)

    def response(self, xml):
        return process_iq(xml, self.store, COMPONENT)

    def assert_error(self, response, condition):
        self.assertIsNone(response.wakeup)
        root = ET.fromstring(response.response)
        self.assertEqual(root.get('type'), 'error', response.response.decode())
        self.assertIsNotNone(root.find('.//' + q(STANZA_ERR, condition)),
                             response.response.decode())

    def test_register_client_and_publish_server(self):
        node, secret = self.register()
        response = self.response(self.publish_xml(node, secret))
        self.assertEqual(ET.fromstring(response.response).get('type'), 'result')
        self.assertIsNotNone(response.wakeup)
        self.assertEqual(response.wakeup.endpoint, self.endpoint)
        self.assertEqual(response.wakeup.node, node)

    def test_reregister_same_node(self):
        self.assertEqual(self.register(), self.register())

    def test_unlisted_domain_rejected(self):
        self.assert_error(self.response(self.register_xml(sender='alice@unlisted.example/mobile')), 'not-authorized')

    def test_release_and_debug_separate(self):
        a = self.register()
        b = self.register(sender='bob@example.org/Debug', app='com.librespan.debug',
                          endpoint='https://fcm.googleapis.com/fcm/send/debug-test')
        self.assertNotEqual(a, b)
        self.assertIsNotNone(self.response(self.publish_xml(*a)).wakeup)
        self.assertIsNotNone(self.response(self.publish_xml(*b, sender='example.org')).wakeup)
        self.assert_error(self.response(self.publish_xml(*a, sender='example.org')), 'not-authorized')

    def test_wrong_publish_secret_rejected(self):
        node, secret = self.register()
        self.assert_error(self.response(self.publish_xml(node, secret + 'x')), 'not-authorized')

    def test_missing_publish_options_rejected(self):
        node, secret = self.register()
        self.assert_error(self.response(self.publish_xml(node, secret, form=False)), 'bad-request')

    def test_missing_notification_rejected(self):
        node, secret = self.register()
        self.assert_error(self.response(self.publish_xml(node, secret, notification=False)), 'bad-request')

    def test_publisher_must_be_server_not_user_or_resource(self):
        node, secret = self.register()
        for sender in ('alice@example.net', 'alice@example.net/mobile',
                       'example.net/resource', 'different.org'):
            with self.subTest(sender=sender):
                self.assert_error(self.response(self.publish_xml(node, secret, sender=sender)),
                                  'not-authorized')

    def test_unknown_node_rejected(self):
        self.assert_error(self.response(self.publish_xml('A' * 40, 'anysecret')), 'not-authorized')

    def test_client_jid_must_have_resource(self):
        self.assert_error(self.response(self.register_xml('alice@example.net')), 'not-authorized')

    def test_no_registration_for_foreign_domain(self):
        # Service accepts account-based registration only from valid resource JID.
        self.assert_error(self.response(self.register_xml('example.net')), 'not-authorized')

    def test_reject_bad_app_or_endpoint(self):
        self.assert_error(self.response(self.register_xml(app='evil.app')), 'not-acceptable')
        self.assert_error(self.response(self.register_xml(endpoint='https://127.0.0.1/x')),
                          'not-acceptable')

    def test_wrong_destination_rejected(self):
        child = ET.Element(q(REG, 'register'), {'app': 'com.librespan'})
        self.assert_error(self.response(self.iq('alice@example.net/mobile', child,
                                                to='example.org')), 'item-not-found')

    def test_unregistration_and_revocation(self):
        node, secret = self.register()
        command = ET.Element(q(REG, 'unregister'), {'app': 'com.librespan', 'node': node})
        resp = self.response(self.iq('alice@example.net/mobile', command))
        self.assertEqual(ET.fromstring(resp.response).get('type'), 'result')
        self.assert_error(self.response(self.publish_xml(node, secret)), 'not-authorized')

    def test_other_account_cannot_unregister(self):
        node, secret = self.register()
        command = ET.Element(q(REG, 'unregister'), {'app': 'com.librespan', 'node': node})
        self.response(self.iq('eve@example.net/mobile', command))
        self.assertIsNotNone(self.response(self.publish_xml(node, secret)).wakeup)

    def test_oversize_xml_rejected(self):
        with self.assertRaises(ProtocolError):
            self.response(b'x' * 9000)

    def test_malformed_xml_rejected(self):
        with self.assertRaises(ProtocolError):
            self.response(b'<iq')

    def test_dtd_rejected(self):
        with self.assertRaises(ProtocolError):
            self.response(b'<!DOCTYPE iq [<!ENTITY x "z">]><iq/>')

    def test_duplicate_publish_secret_rejected(self):
        node, secret = self.register()
        doc = ET.fromstring(self.publish_xml(node, secret))
        x = doc.find('.//' + q(DATA_FORM, 'x'))
        field = ET.SubElement(x, q(DATA_FORM, 'field'), {'var': 'secret'})
        ET.SubElement(field, q(DATA_FORM, 'value')).text = secret
        self.assert_error(self.response(ET.tostring(doc)), 'bad-request')

    def test_no_unauthorized_data_in_iq_error(self):
        node, secret = self.register()
        response = self.response(self.publish_xml(node, secret + 'secret-leak'))
        self.assertNotIn(b'secret-leak', response.response)
        self.assertNotIn(self.endpoint.encode(), response.response)


if __name__ == '__main__':
    unittest.main(verbosity=2)
