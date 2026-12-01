"""Offline bridge from trusted XMPP IQ stanzas into the durable wakeup queue.

A trusted XEP-0114 router MUST authenticate the
component stream and assert sender JIDs before this function handles IQs.
No network I/O is performed by this module.
"""

from __future__ import annotations

import logging
import sqlite3
from xml.etree import ElementTree as ET

from push_delivery import DeliveryError, DeliveryQueue, QueueFull
from push_protocol import GatewayResult, ProtocolError, _reply, process_iq

log = logging.getLogger(__name__)


class UntrustedStanzaError(RuntimeError):
    """Caller failed to establish trusted XMPP component transport."""


class GatewayBridge:
    """Handle one authenticated, component-routed IQ, persisting before ACK.

    The trust flag is an explicit fail-closed API guard, NOT authentication.
    In production only a successfully authenticated ComponentXMPP session may
    call this method with trusted_router=True. Do not call from public HTTP.
    """

    def __init__(self, store, queue: DeliveryQueue, component_jid: str):
        self.store = store
        self.queue = queue
        self.component_jid = component_jid

    def process(self, xml: bytes | str, *, trusted_router: bool = False) -> bytes | None:
        if not trusted_router:
            raise UntrustedStanzaError("authenticated XMPP router required")
        try:
            result: GatewayResult = process_iq(xml, self.store, self.component_jid)
        except ProtocolError:
            # Oversized, non-XML, DTD-bearing or unsafe-to-parse input: no reply.
            # Never log the raw XML, which may contain secret and/or endpoints.
            log.warning("rejected malformed inbound IQ")
            return None

        if result.wakeup is None:
            return result.response

        # process_iq already verified sender domain, node and publish secret.
        # Never send an XMPP success reply before committing this write.
        try:
            inserted = self.queue.enqueue(result.wakeup.node)
            log.info("PUBLISH_QUEUED inserted=%s", "yes" if inserted else "no")
        except QueueFull:
            log.warning("XMPP push queue at capacity")
            return self._error(xml, 'resource-constraint', 'wait')
        except (sqlite3.Error, OSError, DeliveryError):
            log.error("XMPP push durable enqueue failed")
            return self._error(xml, 'service-unavailable', 'wait')
        except Exception:
            # Fail closed for unexpected storage failures as well.
            log.error("XMPP push enqueue unexpected error")
            return self._error(xml, 'internal-server-error', 'wait')
        return result.response

    @staticmethod
    def _error(xml: bytes | str, condition: str, error_type: str) -> bytes:
        root = ET.fromstring(xml)
        return _reply(root, error=ProtocolError(condition, error_type=error_type))
