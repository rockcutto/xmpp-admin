"""Offline XMPP IQ parser for a LibreSpan XEP-0357 gateway prototype.

No TCP connection and no outbound Web Push. Callers MUST provide IQ stanzas
that have passed the XMPP router's authenticated-domain checks. A production
component must queue authorized wakeups durably before sending IQ acknowledgments.

Registration IQ is a custom, NOT standard XMPP namespace. Both Android apps
must implement it; provisioning XEP-0357 on the user's XMPP server is separate.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional
from xml.etree import ElementTree as ET

from push_core import RegistrationError, RegistrationStore, normalize_account_jid

REG = 'urn:librespan:push:registration:1'
PUSH = 'urn:xmpp:push:0'
PUBSUB = 'http://jabber.org/protocol/pubsub'
DATA_FORM = 'jabber:x:data'
PUBSUB_OPTS = 'http://jabber.org/protocol/pubsub#publish-options'
STANZA_ERR = 'urn:ietf:params:xml:ns:xmpp-stanzas'
MAX_IQ_BYTES = 8192
MAX_XML_NODES = 64
MAX_XML_DEPTH = 12


class ProtocolError(Exception):
    def __init__(self, condition: str = 'bad-request', *, error_type: str = 'modify'):
        self.condition = condition
        self.error_type = error_type
        super().__init__(condition)


@dataclass(frozen=True)
class Wakeup:
    """Transport input. endpoint and keys are private: never log or return to client."""
    endpoint: str
    p256dh: str
    auth: str
    node: str


@dataclass(frozen=True)
class GatewayResult:
    response: bytes
    wakeup: Optional[Wakeup] = None


def _q(namespace: str, local: str) -> str:
    return f'{{{namespace}}}{local}'


def _tag_ns(tag: str) -> str:
    return tag.split('}', 1)[0][1:] if tag.startswith('{') else ''


def _children(parent, name: str, ns: str):
    return [x for x in parent if x.tag == _q(ns, name)]


def _one(parent, name: str, ns: str):
    nodes = _children(parent, name, ns)
    if len(nodes) != 1:
        raise ProtocolError('bad-request')
    return nodes[0]


def _plain_text(node, max_length: int) -> str:
    if len(node) or node.attrib or (node.tail and node.tail.strip()):
        raise ProtocolError('bad-request')
    text = node.text or ''
    if not text or len(text) > max_length:
        raise ProtocolError('bad-request')
    return text


def _check_shape(root, expected_ns: str):
    if root.tag != _q(expected_ns, 'iq') or root.attrib.get('type') != 'set':
        raise ProtocolError('bad-request')
    if not root.attrib.get('id') or len(root.attrib['id']) > 128:
        raise ProtocolError('bad-request')
    if len(root) != 1:
        raise ProtocolError('bad-request')


def _validate_tree(root):
    stack = [(root, 1)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if depth > MAX_XML_DEPTH or count > MAX_XML_NODES:
            raise ProtocolError('policy-violation', error_type='cancel')
        stack.extend((child, depth + 1) for child in node)


def _reply(iq, payload=None, error: ProtocolError | None = None) -> bytes:
    ns = _tag_ns(iq.tag)
    resp = ET.Element(_q(ns, 'iq'), {'type': 'error' if error else 'result'})
    # Never copy untrusted arbitrary XML or attributes into responses.
    if iq.get('id'):
        resp.set('id', iq.get('id')[:128])
    if iq.get('to'):
        resp.set('from', iq.get('to'))
    if iq.get('from'):
        resp.set('to', iq.get('from'))
    if error:
        err = ET.SubElement(resp, _q(ns, 'error'), {'type': error.error_type})
        ET.SubElement(err, _q(STANZA_ERR, error.condition))
    elif payload is not None:
        resp.append(payload)
    return ET.tostring(resp, encoding='utf-8', xml_declaration=False)


def _require_client_jid(raw_from: str) -> str:
    if not raw_from or '/' not in raw_from:
        raise ProtocolError('not-authorized', error_type='auth')
    bare, resource = raw_from.split('/', 1)
    if not resource:
        raise ProtocolError('not-authorized', error_type='auth')
    try:
        return normalize_account_jid(bare)[0]
    except RegistrationError:
        raise ProtocolError('not-authorized', error_type='auth') from None


def _parse_register(command, raw_from, store):
    account = _require_client_jid(raw_from)
    if account.rsplit('@', 1)[1] not in store.allowed_domains:
        raise ProtocolError('not-authorized', error_type='auth')
    if command.attrib.keys() != {'app'} or len(command) != 3:
        raise ProtocolError('bad-request')
    keys = ('endpoint', 'p256dh', 'auth')
    values = {key: _plain_text(_one(command, key, REG), 1400) for key in keys}
    try:
        entry = store.register(
            app_package=command.get('app'), account_jid=account,
            endpoint=values['endpoint'], p256dh=values['p256dh'],
            auth_secret=values['auth'])
    except RegistrationError:
        raise ProtocolError('not-acceptable') from None
    return ET.Element(_q(REG, 'registered'), {'node': entry.node, 'secret': entry.secret})


def _parse_unregister(command, raw_from, store):
    account = _require_client_jid(raw_from)
    if len(command) or (command.text and command.text.strip()):
        raise ProtocolError('bad-request')
    try:
        # Do not indicate whether a registration existed (avoid enumeration).
        if set(command.attrib) == {'app', 'node'}:
            node = command.get('node', '')
            if not 16 <= len(node) <= 200:
                raise ProtocolError('bad-request')
            store.disable(node=node, account_jid=account, app_package=command.get('app'))
        elif set(command.attrib) == {'app', 'endpoint'}:
            store.disable_endpoint(endpoint=command.get('endpoint'), account_jid=account,
                                   app_package=command.get('app'))
        else:
            raise ProtocolError('bad-request')
    except RegistrationError:
        raise ProtocolError('not-acceptable') from None
    return ET.Element(_q(REG, 'unregistered'))


def _extract_secret(options):
    # XEP-0357 publish-options must carry a single correctly formed submit form.
    if len(options) != 1:
        raise ProtocolError('bad-request')
    form = _one(options, 'x', DATA_FORM)
    if form.attrib != {'type': 'submit'}:
        raise ProtocolError('bad-request')
    fields = {}
    for field in form:
        if field.tag != _q(DATA_FORM, 'field'):
            raise ProtocolError('bad-request')
        var = field.get('var')
        if set(field.attrib) != {'var'} and not (
                var == 'FORM_TYPE' and field.attrib == {'var': 'FORM_TYPE', 'type': 'hidden'}):
            raise ProtocolError('bad-request')
        if var in fields or var not in ('FORM_TYPE', 'secret'):
            raise ProtocolError('bad-request')
        fields[var] = _plain_text(_one(field, 'value', DATA_FORM), 512)
        if len(field) != 1:
            raise ProtocolError('bad-request')
    if fields.get('FORM_TYPE') != PUBSUB_OPTS or not fields.get('secret'):
        raise ProtocolError('not-authorized', error_type='auth')
    return fields['secret']


def _parse_publish(pubsub, raw_from, store):
    # Only authenticated server-domain JIDs may publish in this pilot.
    # The router MUST validate the origin; this text test is not an S2S check.
    if not raw_from or '@' in raw_from or '/' in raw_from or ':' in raw_from:
        raise ProtocolError('not-authorized', error_type='auth')
    if len(pubsub) != 2 or pubsub.attrib:
        raise ProtocolError('bad-request')
    publish = _one(pubsub, 'publish', PUBSUB)
    options = _one(pubsub, 'publish-options', PUBSUB)
    if set(publish.attrib) != {'node'} or len(publish) != 1:
        raise ProtocolError('bad-request')
    node = publish.get('node', '')
    if not 16 <= len(node) <= 200:
        raise ProtocolError('bad-request')
    item = _one(publish, 'item', PUBSUB)
    if len(item) != 1 or any(k not in ('id',) for k in item.attrib):
        raise ProtocolError('bad-request')
    _one(item, 'notification', PUSH)
    secret = _extract_secret(options)
    subscription = store.authorized_subscription(node, raw_from, secret)
    if not subscription:
        raise ProtocolError('not-authorized', error_type='auth')
    return Wakeup(endpoint=subscription['endpoint'],
                  p256dh=subscription['keys']['p256dh'],
                  auth=subscription['keys']['auth'], node=node)


def process_iq(xml: bytes | str, store: RegistrationStore, component_jid: str) -> GatewayResult:
    """Parse a synthetic IQ and return a response and optional authorized wakeup.

    IMPORTANT: DO NOT send the response for an authorized publish until the
    wakeup has been durably enqueued or the delivery outcome decided. This
    function is offline protocol logic only, NOT a network server.
    """
    if isinstance(xml, str):
        xml = xml.encode('utf-8')
    if not isinstance(xml, bytes) or len(xml) > MAX_IQ_BYTES:
        raise ProtocolError('policy-violation', error_type='cancel')
    # This offline parser accepts complete XML documents only. Do not allow
    # DTD / entity declarations before ElementTree parses any attacker input.
    if b'<!DOCTYPE' in xml or b'<!ENTITY' in xml:
        raise ProtocolError('bad-request')
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        raise ProtocolError('bad-request') from None
    _validate_tree(root)
    try:
        _check_shape(root, _tag_ns(root.tag))
        if _tag_ns(root.tag) not in ('', 'jabber:component:accept'):
            raise ProtocolError('bad-request')
        if root.get('to') != component_jid:
            raise ProtocolError('item-not-found', error_type='cancel')
        command = root[0]
        sender = root.get('from', '')
        if command.tag == _q(REG, 'register'):
            payload = _parse_register(command, sender, store)
            return GatewayResult(_reply(root, payload))
        if command.tag == _q(REG, 'unregister'):
            payload = _parse_unregister(command, sender, store)
            return GatewayResult(_reply(root, payload))
        if command.tag == _q(PUBSUB, 'pubsub'):
            wakeup = _parse_publish(command, sender, store)
            return GatewayResult(_reply(root), wakeup)
        raise ProtocolError('feature-not-implemented', error_type='cancel')
    except ProtocolError as err:
        return GatewayResult(_reply(root, error=err))
