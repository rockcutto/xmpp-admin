"""Offline core for LibreSpan XMPP-to-WebPush gateway.

Does not connect to XMPP or send HTTP requests. The registration functions are
intended to be called only after an authenticated XMPP registration request has
been validated by the future component.
"""

from __future__ import annotations

import base64
from contextlib import closing
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec

SUPPORTED_APPS = frozenset({"com.librespan.debug", "com.librespan"})
_SIMPLE_DOMAIN = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")


class RegistrationError(ValueError):
    pass


@dataclass(frozen=True)
class Registration:
    node: str
    secret: str
    app_package: str
    account_jid: str


def normalize_account_jid(jid: str) -> tuple[str, str]:
    """Conservative ASCII JID normalization for pilot; XMPP parser will validate upstream."""
    if not isinstance(jid, str) or len(jid) > 1023 or "/" in jid or jid.count("@") != 1:
        raise RegistrationError("Expected a bare account JID")
    name, domain = jid.rsplit("@", 1)
    if not name or len(name) > 255 or any(ord(c) < 33 for c in name):
        raise RegistrationError("Invalid JID localpart")
    domain = domain.lower().rstrip(".")
    if not _SIMPLE_DOMAIN.fullmatch(domain) or ".." in domain or "." not in domain:
        raise RegistrationError("Invalid JID domain")
    return f"{name}@{domain}", domain


def decode_b64url(value: str) -> bytes:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise RegistrationError("Invalid base64url value")
    try:
        encoded = value.encode("ascii")
        if not re.fullmatch(rb"[A-Za-z0-9_-]+={0,2}", encoded):
            raise ValueError("invalid characters")
        return base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4))
    except (ValueError, UnicodeError, base64.binascii.Error) as exc:
        raise RegistrationError("Invalid base64url value") from exc


def validate_keys(p256dh: str, auth_secret: str) -> None:
    pub = decode_b64url(p256dh)
    auth = decode_b64url(auth_secret)
    if len(pub) != 65 or pub[0] != 4 or len(auth) != 16:
        raise RegistrationError("Invalid Web Push key sizes")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub)
    except ValueError as exc:
        raise RegistrationError("Invalid Web Push elliptic-curve key") from exc


def validate_endpoint(endpoint: str, allowed_hosts: Iterable[str]) -> str:
    """Strict allowlist. No redirects, no HTTP, no IP literals or arbitrary ports."""
    if not isinstance(endpoint, str) or len(endpoint) > 1000 or any(ord(c) < 32 or ord(c) == 127 for c in endpoint):
        raise RegistrationError("Invalid endpoint")
    try:
        url = urlsplit(endpoint)
        port = url.port
        host = (url.hostname or "").lower().rstrip(".")
    except ValueError as exc:
        raise RegistrationError("Malformed endpoint") from exc
    allowed = {h.lower().rstrip(".") for h in allowed_hosts}
    if (url.scheme != "https" or not host or host not in allowed or not url.path
            or url.username or url.password or url.fragment or port not in (None, 443)
            or "@" in url.netloc or "\\" in endpoint or endpoint.strip() != endpoint):
        raise RegistrationError("Endpoint must be HTTPS on an explicitly allowed host")
    if not _SIMPLE_DOMAIN.fullmatch(host) or ".." in host or not any(c.isalpha() for c in host):
        raise RegistrationError("Invalid endpoint hostname")
    return endpoint


class RegistrationStore:
    def __init__(self, path: str | Path, allowed_hosts: Iterable[str], *,
                 allowed_domains: Iterable[str]):
        self.path = Path(path)
        self.allowed_hosts = frozenset(allowed_hosts)
        self.allowed_domains = frozenset(d.lower() for d in allowed_domains)
        if not self.allowed_domains:
            raise RegistrationError("Account domain allowlist cannot be empty")
        if not self.allowed_hosts:
            raise RegistrationError("Endpoint allowlist cannot be empty")
        if not self.path.is_file():
            raise RegistrationError("Database not initialized")

    def register(self, *, app_package: str, account_jid: str, endpoint: str,
                 p256dh: str, auth_secret: str) -> Registration:
        if app_package not in SUPPORTED_APPS:
            raise RegistrationError("Unrecognized application package")
        jid, publisher_domain = normalize_account_jid(account_jid)
        if publisher_domain not in self.allowed_domains:
            raise RegistrationError("Account domain is not allowed")
        endpoint = validate_endpoint(endpoint, self.allowed_hosts)
        validate_keys(p256dh, auth_secret)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            # Keep established IDs and secrets stable across re-registrations.
            existing = db.execute("""SELECT node, publish_secret, disabled_at FROM registrations
                                     WHERE app_package = ? AND account_jid = ? AND endpoint = ?""",
                                  (app_package, jid, endpoint)).fetchone()
            if existing and existing[2] is None:
                node, secret, _ = existing
                if not secret:
                    raise RegistrationError("Legacy registration has no publish secret; reject")
                db.execute("""UPDATE registrations SET p256dh=?, auth_secret=?, updated_at=?
                              WHERE node=?""", (p256dh, auth_secret, int(time.time()), node))
                return Registration(node, secret, app_package, jid)
            # Bound storage and registration churn. Existing active entries may renew.
            if db.execute("SELECT COUNT(*) FROM registrations WHERE account_jid=? AND disabled_at IS NULL", (jid,)).fetchone()[0] >= 16:
                raise RegistrationError("Account subscription limit reached")
            if not existing and db.execute("SELECT COUNT(*) FROM registrations").fetchone()[0] >= 10000:
                raise RegistrationError("Gateway subscription limit reached")
            node = secrets.token_urlsafe(32)
            secret = secrets.token_urlsafe(32)
            if existing:
                # Re-registering an explicitly disabled endpoint rotates the
                # node + publication secret so an old publisher cannot reuse it.
                db.execute("""UPDATE registrations SET node=?, publish_secret=?, disabled_at=NULL,
                              p256dh=?, auth_secret=?, updated_at=?, failure_count=0
                              WHERE app_package=? AND account_jid=? AND endpoint=?""",
                    (node, secret, p256dh, auth_secret, int(time.time()), app_package, jid, endpoint))
            else:
                db.execute("""INSERT INTO registrations
                    (node, app_package, account_jid, publisher_domain, endpoint,
                     p256dh, auth_secret, publish_secret)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (node, app_package, jid, publisher_domain, endpoint,
                     p256dh, auth_secret, secret))
            return Registration(node, secret, app_package, jid)

    def authorized_subscription(self, node: str, sender: str, publish_secret: str):
        """Return subscription only if the server JID and secret match. Never log it."""
        if not node or not sender or not publish_secret or "/" in sender or "@" in sender:
            return None
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            row = db.execute("""SELECT publisher_domain, endpoint, p256dh, auth_secret,
                                       publish_secret FROM registrations
                                WHERE node=? AND disabled_at IS NULL""", (node,)).fetchone()
        if not row:
            return None
        publisher, endpoint, p256dh, auth, stored_secret = row
        if publisher not in self.allowed_domains or not stored_secret or sender.lower().rstrip(".") != publisher:
            return None
        if not secrets.compare_digest(publish_secret, stored_secret):
            return None
        # Retest the allowlist before any delivery. The future transport must
        # ALSO reject redirects and defend against DNS rebinding.
        validate_endpoint(endpoint, self.allowed_hosts)
        return {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}

    def disable(self, *, node: str, account_jid: str, app_package: str) -> bool:
        jid, _ = normalize_account_jid(account_jid)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            result = db.execute("""UPDATE registrations SET disabled_at=?, updated_at=?
                                    WHERE node=? AND account_jid=? AND app_package=?
                                    AND disabled_at IS NULL""",
                (int(time.time()), int(time.time()), node, jid, app_package))
            return result.rowcount == 1

    def disable_endpoint(self, *, endpoint: str, account_jid: str, app_package: str) -> bool:
        """Idempotent recovery when the client lost the registration IQ result.

        Scope revocation to authenticated owner + app. Match the stored URL exactly,
        including when the administrator removed its host from the allowlist.
        """
        jid, _ = normalize_account_jid(account_jid)
        if not isinstance(endpoint, str) or not endpoint or len(endpoint) > 1000:
            raise RegistrationError("Invalid endpoint")
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            result = db.execute("""UPDATE registrations SET disabled_at=?, updated_at=?
                                    WHERE endpoint=? AND account_jid=? AND app_package=?
                                    AND disabled_at IS NULL""",
                (int(time.time()), int(time.time()), endpoint, jid, app_package))
            return result.rowcount > 0
