"""Offline integration regressions for v0.4; no socket, no real push sends."""

from __future__ import annotations

import base64
import os
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from push_core import RegistrationStore
from push_delivery import DeliveryQueue, QueueFull
from push_gateway import GatewayBridge, UntrustedStanzaError
from push_protocol import DATA_FORM, PUBSUB, PUBSUB_OPTS, PUSH, REG, STANZA_ERR

COMP = 'push.example.org'
NS = 'jabber:component:accept'


def q(ns, tag):
    return '{%s}%s' % (ns, tag)


def iq_xml(sender, contents, *, id='t1'):
    root = ET.Element(q(NS, 'iq'), {'type': 'set', 'from': sender,
                                   'to': COMP, 'id': id})
    root.append(contents)
    return ET.tostring(root, encoding='utf-8')


def registration_xml(sender='alice@example.net/mobile', app='com.librespan'):
    cmd = ET.Element(q(REG, 'register'), {'app': app})
    endpoint = ET.SubElement(cmd, q(REG, 'endpoint'))
    endpoint.text = 'https://fcm.googleapis.com/fcm/send/offline-test'
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962,
                                           serialization.PublicFormat.UncompressedPoint)
    p256dh = base64.urlsafe_b64encode(public).decode().rstrip('=')
    ET.SubElement(cmd, q(REG, 'p256dh')).text = p256dh
    ET.SubElement(cmd, q(REG, 'auth')).text = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip('=')
    return iq_xml(sender, cmd)


def published_xml(node, secret, sender='example.net', *, id='p1'):
    root = ET.Element(q(PUBSUB, 'pubsub'))
    pub = ET.SubElement(root, q(PUBSUB, 'publish'), {'node': node})
    item = ET.SubElement(pub, q(PUBSUB, 'item'))
    ET.SubElement(item, q(PUSH, 'notification'))
    opts = ET.SubElement(root, q(PUBSUB, 'publish-options'))
    form = ET.SubElement(opts, q(DATA_FORM, 'x'), {'type': 'submit'})
    for name, val in [('FORM_TYPE', PUBSUB_OPTS), ('secret', secret)]:
        field = ET.SubElement(form, q(DATA_FORM, 'field'), {'var': name})
        ET.SubElement(field, q(DATA_FORM, 'value')).text = val
    return iq_xml(sender, root, id=id)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / 'push.db'
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript('''
                CREATE TABLE registrations (
                    node TEXT PRIMARY KEY, app_package TEXT NOT NULL,
                    account_jid TEXT NOT NULL, publisher_domain TEXT NOT NULL,
                    endpoint TEXT NOT NULL, p256dh TEXT NOT NULL,
                    auth_secret TEXT NOT NULL, publish_secret TEXT NOT NULL,
                    created_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    disabled_at INTEGER, last_success_at INTEGER,
                    failure_count INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (app_package, account_jid, endpoint)
                );
            ''')
        self.store = RegistrationStore(self.db, {'fcm.googleapis.com'}, allowed_domains={'example.org', 'example.net', 'example.test'})
        self.queue = DeliveryQueue(self.db, max_pending=10)
        self.queue.initialize()
        self.bridge = GatewayBridge(self.store, self.queue, COMP)
        registered = ET.fromstring(self.bridge.process(registration_xml(), trusted_router=True))
        self.assertEqual(registered.get('type'), 'result')
        payload = registered.find(q(REG, 'registered'))
        self.node = payload.get('node')
        self.secret = payload.get('secret')

    def tearDown(self):
        self.tmp.cleanup()

    def handle(self, xml):
        return ET.fromstring(self.bridge.process(xml, trusted_router=True))

    def test_untrusted_transport_refused(self):
        with self.assertRaises(UntrustedStanzaError):
            self.bridge.process(published_xml(self.node, self.secret))
        self.assertEqual(self.queue.stats().get('pending', 0), 0)

    def test_authenticated_publish_queue_before_ack(self):
        xml = published_xml(self.node, self.secret)
        result = self.handle(xml)
        self.assertEqual(result.get('type'), 'result')
        self.assertEqual(self.queue.stats().get('pending', 0), 1)

    def test_duplicate_publication_is_acked_but_not_requeued(self):
        xml = published_xml(self.node, self.secret)
        self.handle(xml)
        second = self.handle(xml)
        self.assertEqual(second.get('type'), 'result')
        self.assertEqual(self.queue.stats().get('pending', 0), 1)

    def test_wrong_secret_no_queue(self):
        result = self.handle(published_xml(self.node, 'wrong-secret'))
        self.assertEqual(result.get('type'), 'error')
        self.assertEqual(self.queue.stats().get('pending', 0), 0)

    def test_wrong_server_no_queue(self):
        result = self.handle(published_xml(self.node, self.secret, sender='evil.example'))
        self.assertEqual(result.get('type'), 'error')
        self.assertEqual(self.queue.stats().get('pending', 0), 0)

    def test_queue_full_returns_error(self):
        with patch.object(self.queue, 'enqueue', side_effect=QueueFull('no space')):
            result = self.handle(published_xml(self.node, self.secret))
        self.assertEqual(result.get('type'), 'error')
        self.assertIsNotNone(result.find('.//' + q(STANZA_ERR, 'resource-constraint')))

    def test_database_error_returns_error_not_ack(self):
        with patch.object(self.queue, 'enqueue', side_effect=sqlite3.OperationalError('test')):
            result = self.handle(published_xml(self.node, self.secret))
        self.assertEqual(result.get('type'), 'error')
        self.assertIsNotNone(result.find('.//' + q(STANZA_ERR, 'service-unavailable')))

    def test_unexpected_error_fails_closed(self):
        with patch.object(self.queue, 'enqueue', side_effect=RuntimeError('test')):
            result = self.handle(published_xml(self.node, self.secret))
        self.assertEqual(result.get('type'), 'error')
        self.assertIsNotNone(result.find('.//' + q(STANZA_ERR, 'internal-server-error')))

    def test_invalid_xml_no_response(self):
        self.assertIsNone(self.bridge.process(b'<!DOCTYPE iq><iq/>', trusted_router=True))

    def test_other_app_registration(self):
        xml = registration_xml('bob@example.org/Debug', 'com.librespan.debug')
        result = self.handle(xml)
        self.assertEqual(result.get('type'), 'result')
        self.assertNotEqual(result.find(q(REG, 'registered')).get('node'), self.node)

    def test_unlisted_domain_refused(self):
        xml = registration_xml('mallory@unlisted.example/Debug', 'com.librespan.debug')
        result = self.handle(xml)
        self.assertEqual(result.get('type'), 'error')

    def test_error_does_not_echo_secret(self):
        secret = 'wrong-secret-do-not-print'
        response = self.bridge.process(published_xml(self.node, secret), trusted_router=True)
        self.assertNotIn(secret.encode(), response)


if __name__ == '__main__':
    unittest.main(verbosity=2)
