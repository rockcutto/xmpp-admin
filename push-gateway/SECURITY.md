# Security and deployment boundaries

**This is an offline-tested deployment candidate, not an independently audited public relay.** Deploy on a dedicated test host first. Report security issues privately to the repository maintainer; do not attach live configuration, subscription records, private keys or raw stanza logs to public issues.

## Implemented safeguards

- Separate non-root service account, root-owned code, private state directory, restricted systemd unit.
- Local-only XEP-0114 listener; trust the authenticated ejabberd router, never arbitrary client assertions about stanza origin.
- Explicit account-domain and endpoint-host allowlists; HTTPS only, default port, no credentials/fragments, no wildcard endpoint hosts.
- DNS resolution rejects non-public, multicast and reserved IPs; the HTTP adapter disables redirects and environment proxies. Verify these properties with the actual installed dependency versions before public use.
- Publication secrets are compared in constant time; revocation is scoped to account/app. New registrations are capped at 16 active entries per account and 10,000 total entries; queue, retries and age are bounded.
- SQLite queue is committed before an authorized publication is acknowledged. Disabled subscriptions are checked again before sending. An HTTP request already in flight cannot be recalled by revocation.
- Application diagnostic events contain only event classes, queue insertion flags and HTTP status. Never enable verbose stanza/HTTP tracing on a live server; third-party logging has not been independently audited.

## Private data

`/etc/librespan-push.env`, `push.db`, any SQLite sidecars/backups and `vapid_private.pem` must stay private. The public VAPID key can be distributed. The database holds account identifiers, endpoint URLs, subscription public keys, auth/publish secrets, timestamps and status data. The wake payload has no message text or attachment content. Delivery providers still observe connection and timing metadata. Protect disks and backups, and restrict administrator access.

## Known limitations and release gates

- Fresh installation only; the installer refuses existing paths and service accounts, and never resets an existing DB, keys or config. No tested migration/automatic updater.
- Install only from a reviewed, trusted release tag/commit. The deployable manifest detects source inconsistencies; it is not a cryptographic signature of the publisher.
- No automatic registration-expiry policy in this candidate; inactive and revoked entries are retained and can exhaust the total registration cap. Plan periodic administrative review and a tested purge/migration policy before broad deployment. Do not delete live records blindly.
- No unrestricted public multi-tenant offering; no independently verified anti-abuse limits for the total incoming stanza rate. Use ejabberd access control and resource limits; restrict allowed domains.
- Local XEP-0114 authentication assumes the local machine and router are trusted. Federation DNS/TLS and cross-domain routing need separate validation.
- Direct dependency versions reflect the pilot; transitive dependencies are not locked. Review the resolved packages, licenses and vulnerability advisories before publishing. The exact runtime versions and live HTTP path were not exercised in this packaging environment.
- No claim of guaranteed Android wake-up: power management, distributor/provider behavior and network availability matter.

See `docs/RELEASE-CHECKLIST.md` before public deployment.
