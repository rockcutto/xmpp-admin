# Protocol and data flow

The gateway is an XMPP component, not an XMPP client account or a public HTTP registration server.

1. LibreSpan obtains a Web Push endpoint and encryption keys from its selected delivery distributor.
2. Over its authenticated XMPP connection, it sends an IQ SET to the gateway component JID. The registration namespace is `urn:librespan:push:registration:1`; `register` carries the application ID and `endpoint`, `p256dh`, `auth` children.
3. The gateway returns `registered` with a node and publication secret. Identical active registration tuples retain their node and secret. This candidate omits the optional expiry attribute; the client has a renewal fallback. A revoked registration gets new node/secret values when reactivated.
4. LibreSpan enables [XEP-0357](https://xmpp.org/extensions/xep-0357.html) on the user's XMPP server using that node, component JID and secret.
5. The XMPP server publishes a notification via PubSub, including XEP-0357 publish options. The gateway validates the router-authenticated publishing domain, active node and secret and commits a bounded queue entry before acknowledging. It does not forward the XMPP notification body.
6. The worker sends the exact UTF-8 wake payload `{"type":"wakeup","v":1}` using encrypted Web Push. The payload is not message content. The client reconnects to XMPP for ordinary synchronization.
7. Client revocation supports `unregister` by `node` or by `endpoint`, scoped to the authenticated account and application. The latter handles a lost registration response. Repeated revocations are idempotent and do not disclose whether a registration exists.

The original gateway stages implement XEP-0114 component transport, local SQLite state and bounded retries. The public candidate permits release/debug app IDs `com.librespan` and `com.librespan.debug`, and explicit XMPP account domain and endpoint hostname allowlists.

## References

- [XEP-0114: Jabber Component Protocol](https://xmpp.org/extensions/xep-0114.html)
- [XEP-0357: Push Notifications](https://xmpp.org/extensions/xep-0357.html)
- [RFC 8030: HTTP Web Push](https://www.rfc-editor.org/rfc/rfc8030)
- [RFC 8291: Web Push encryption](https://www.rfc-editor.org/rfc/rfc8291)
- [RFC 8292: VAPID](https://www.rfc-editor.org/rfc/rfc8292)
- [UnifiedPush](https://unifiedpush.org/)
- [LibreSpan client registration implementation](https://github.com/rockcutto/librespan/blob/fix/095-ui-responsiveness/src/main/java/eu/siacs/conversations/xmpp/PushGatewayProtocol.java)

This registration namespace is LibreSpan-specific. Supporting XEP-0357 alone does not make an arbitrary push gateway compatible. A successful XMPP IQ or HTTP response does not constitute device delivery or message acknowledgement.
