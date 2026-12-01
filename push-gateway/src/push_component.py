"""Slixmpp XEP-0114 adapter; runtime is managed by push_run.py.

XMPP acknowledgement means durably queued, not delivered to Android.
Only an authenticated, local ejabberd component connection is trusted.
"""

from __future__ import annotations

import logging
from xml.etree import ElementTree as ET

from push_gateway import GatewayBridge, UntrustedStanzaError

try:
    from slixmpp.componentxmpp import ComponentXMPP
    from slixmpp.xmlstream.handler import Callback
    from slixmpp.xmlstream.matcher import StanzaPath
except ImportError:
    ComponentXMPP = None
    Callback = None
    StanzaPath = None

log = logging.getLogger(__name__)


# The class is defined even in environments lacking Slixmpp, so unit tests
# may import the staging code without accidentally creating a network service.
class LibreSpanPushComponent(ComponentXMPP if ComponentXMPP else object):
    """XEP-0114 receiver. Only a trusted server connection may reach this."""

    def __init__(self, jid: str, secret: str, host: str, port: int,
                 bridge: GatewayBridge):
        if ComponentXMPP is None:
            raise RuntimeError("slixmpp is required for XMPP component")
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("v0.4 only permits loopback XMPP component transport")
        if jid != bridge.component_jid:
            raise ValueError("component JID and bridge JID mismatch")
        if not 1 <= int(port) <= 65535:
            raise ValueError("invalid port")
        super().__init__(jid, secret, host, int(port))
        self.bridge = bridge
        self.register_plugin('xep_0030')
        # XEP-0030 pubsub/push discovery required by XEP-0357.
        self['xep_0030'].add_identity(category='pubsub', itype='push', name='LibreSpan Push')
        self['xep_0030'].add_feature('urn:xmpp:push:0')
        # Accept all IQ sets addressed to this component. Unknown commands are
        # rejected by process_iq rather than silently receiving ACKs.
        self.register_handler(Callback(
            'LibreSpan Push IQ Set', StanzaPath('iq@type=set'), self._handle_set_iq))
        self._session_authenticated = False
        self.add_event_handler('session_start', self._on_session_start)
        self.add_event_handler('disconnected', self._on_disconnected)

    def _on_session_start(self, _event):
        self._session_authenticated = True
        log.info('XMPP push component authenticated')

    def _on_disconnected(self, _event):
        self._session_authenticated = False
        log.warning('XMPP push component disconnected')

    def _handle_set_iq(self, iq):
        if not self._session_authenticated:
            # Never process messages from a component handshake that has not
            # completed, even if a test directly invokes this handler.
            log.warning('XMPP push IQ ignored before component authentication')
            return
        try:
            serialized = ET.tostring(iq.xml, encoding='utf-8')
            is_publish = any(child.tag == '{http://jabber.org/protocol/pubsub}pubsub' for child in iq.xml)
            log.info('IQ_RECEIVED kind=%s', 'pubsub' if is_publish else 'other')
            reply = self.bridge.process(serialized, trusted_router=True)
        except UntrustedStanzaError:
            return
        except Exception:
            # No attacker-controlled exception messages / IQ XML in logs.
            log.error('XMPP push handler failed')
            return
        if reply is not None:
            # Stream-safe ElementTree serialization from push_protocol._reply.
            try:
                parsed_reply = ET.fromstring(reply)
            except ET.ParseError:
                log.error('XMPP push handler produced malformed IQ reply')
                return
            if is_publish and parsed_reply.get('type') == 'error':
                log.info('PUBLISH_REJECTED')
            self.send_xml(parsed_reply)
