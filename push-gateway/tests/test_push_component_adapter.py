"""Offline tests of adapter methods; doesn't create XMPP sockets."""
from __future__ import annotations

import unittest
from xml.etree import ElementTree as ET
from unittest.mock import MagicMock

from push_component import LibreSpanPushComponent


class FakeIq:
    def __init__(self, raw):
        self.xml = ET.fromstring(raw)


class FakeBridge:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def process(self, raw, *, trusted_router):
        self.calls.append((raw, trusted_router))
        return self.result


class FakeComponent:
    def __init__(self, authenticated, result):
        self._session_authenticated = authenticated
        self.bridge = FakeBridge(result)
        self.sent = []

    def send_xml(self, xml):
        self.sent.append(ET.tostring(xml))


REQUEST = b'<iq xmlns="jabber:component:accept" type="set" id="t" to="push.example.org" from="example.net"><pubsub xmlns="http://jabber.org/protocol/pubsub"/></iq>'
REPLY = b'<iq xmlns="jabber:component:accept" type="error" id="t" to="example.net" from="push.example.org"/>'


class ComponentAdapterTests(unittest.TestCase):
    def test_disconnected_component_must_not_process_or_send(self):
        fake = FakeComponent(False, REPLY)
        LibreSpanPushComponent._handle_set_iq(fake, FakeIq(REQUEST))
        self.assertFalse(fake.bridge.calls)
        self.assertFalse(fake.sent)

    def test_authenticated_component_sends_xml(self):
        fake = FakeComponent(True, REPLY)
        LibreSpanPushComponent._handle_set_iq(fake, FakeIq(REQUEST))
        self.assertEqual(len(fake.bridge.calls), 1)
        self.assertTrue(fake.bridge.calls[0][1])
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(ET.fromstring(fake.sent[0]).get('type'), 'error')

    def test_bad_xml_reply_not_sent(self):
        fake = FakeComponent(True, b'invalid-xml')
        LibreSpanPushComponent._handle_set_iq(fake, FakeIq(REQUEST))
        self.assertEqual(len(fake.sent), 0)

    def test_none_response_not_sent(self):
        fake = FakeComponent(True, None)
        LibreSpanPushComponent._handle_set_iq(fake, FakeIq(REQUEST))
        self.assertEqual(fake.sent, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
