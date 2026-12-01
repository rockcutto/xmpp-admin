# XMPP Admin modular server setup

[Русская инструкция](SERVER-STACK.ru.md)

> Integration candidate, not production-ready. The bundled LibreSpan Push Gateway is based on RC.2 with the http-ece packaging fix. A fresh live ejabberd deployment and Android end-to-end test are still required. Confirm the gateway license before a stable public release.

## Choose your installation

- **Existing ejabberd**: install the panel, the gateway, or both; the installer does not rewrite or reload your server. Existing component state is preserved.
- **New ejabberd**: install the pinned official ProcessOne 26.09 DEB, bootstrap a single XMPP domain and choose the optional panel and gateway. The default is a loopback-only test profile. Public service is explicit, requires a trusted TLS certificate and a fresh protected host. Optional federation is off by default.

Recommended host: Ubuntu 24.04 LTS, amd64 or arm64, systemd; Python 3.12+ for Push and Go 1.22+ for the panel. Install `git`, `curl`, `openssl`, `ca-certificates`, `iproute2` first. Use a trusted, reviewed Git checkout; pin a commit or release tag for deployment.

```bash
git clone --branch feature/modular-server-stack https://github.com/rockcutto/xmpp-admin.git
cd xmpp-admin
sudo bash setup.sh
# Russian wizard: sudo bash setup.sh --lang ru
```

The wizard previews its plan and asks for confirmation. CLI mode is read-only unless `--apply` is supplied:

```bash
bash setup.sh --ejabberd existing --domain example.org --admin --push --plan
sudo bash setup.sh --ejabberd existing --domain example.org --admin --push --apply
```

Remove `--admin` or `--push` to select just one component. For a nonstandard local server provide `--ctl`, `--config`, and optionally `--api`. Do not embed credentials in URLs. For existing hosts, the administrator must merge the provided fragments and configure the API account according to the [panel README](../README.md), then validate/reload ejabberd. The gateway is installed but not started until the XEP-0114 listener is configured. See [gateway installation](../push-gateway/docs/INSTALL-EN.md). If the original ejabberd config is not accessible to the panel, set explicit domain/API configuration or provide a reviewed sanitized copy; do not grant access to private keys. Legacy group memberships are reported and must be reviewed manually before adding secrets.

## Attach monitoring to existing running services

Use this standalone mode when XMPP Admin and LibreSpan Push Gateway are already installed natively and running. It is based on the live Neo integration. The automated path itself must still be tested on a systemd host.

```bash
bash setup.sh --push-status --plan
sudo bash setup.sh --push-status --apply
```

The Russian/English wizard also offers mode 3. No domain, ejabberdctl, fresh gateway installation, APT or Python package installation is needed. The existing gateway must have the supported database schema, environment and public VAPID key at the standard paths. The mode uses system Python 3 (including Ubuntu 20.04's Python 3.8) and Go 1.22+ already installed. It requires the standard native panel binary and service identities, a locally reachable HTTP listener and passing existing `healthz`/`readyz` probes. Nonstandard installations or incompatible databases are refused rather than modified. Use only a trusted reviewed checkout; do not run another installer concurrently.

The mode checks the running services and reads the database under the gateway UID before any deployment. It builds/tests the panel with bounded Go parallelism, adds only the status group and missing exporter files, verifies a fresh status snapshot as the panel user, and enables the timer. Existing exporter files must match the reviewed sources; custom files are not overwritten. It preserves configuration, database, keys and API credentials. It keeps a root-only binary backup in `/var/backups/xmpp-admin.*`, atomically replaces the executable, restarts only XMPP Admin and verifies its health, readiness and loaded group. If those checks fail, it restores the old binary and checks readiness again. The additive exporter files/group/timer may remain after rollback. Repeating the command with the same binary and loaded group does not restart the panel. The rollback covers ordinary failures and interruption handled by the process, not power loss or forced termination.

After `PUSH STATUS UPDATE OK`, open Health and Rooms in the authenticated panel and verify the live values. The probes verify service readiness, not browser rendering or device delivery. `bash setup.sh --doctor` includes the status timer. The operation does not edit/restart ejabberd or Push Gateway with the standard units.

## New host

Use a **clean** VPS or disposable VM only. Block inbound XMPP/HTTP ports at an external firewall during bootstrap; official DEB scripts may briefly start the vendor default listeners. The setup verifies the official release artifact SHA-256 and package metadata, then disables/stops the stock service before configuring the new instance. It refuses an existing or partial ejabberd installation. If startup fails, the candidate and initial credentials are retained under `/etc/xmpp-stack` (root-only), the vendor config is restored and the server stopped. Do not rerun `new` over partial state.

Local-only smoke test (self-signed certificate, seven days, not for production):

```bash
sudo bash setup.sh --ejabberd new --domain example.org --admin --push --firewall-ready --apply
```

Public IPv4 service: configure DNS and obtain a trusted certificate first. Supply fullchain and matching unencrypted PEM key; setup checks certificate trust, hostname, validity and key match, then copies to restricted ejabberd paths.

```bash
sudo bash setup.sh --ejabberd new --domain example.org --admin --push \
  --public --cert /path/fullchain.pem --key /path/privkey.pem \
  --firewall-ready --apply
```

Open 5222/STARTTLS and 5443/HTTPS only after verifying the server. Federation is off by default; `--federation` enables 5269 with required TLS, and requires separate DNS/TLS verification for service domains. 5281 (API), 5347 (component), 8090 (panel) stay private. nginx, certificate issuance/renewal, DNS, firewall rules and TURN are manual, not silently installed. Renew certificates by replacing the protected copies `/opt/ejabberd/conf/xmpp-stack-{fullchain,key}.pem` with the same permissions and reloading the server. The generated profile includes SQLite MAM, MUC, PEP, HTTP Upload and XEP-0198; selected modules add invitations/API or XEP-0357. No open registration is enabled.

Store the initial account credentials from `/etc/xmpp-stack/initial-credentials` securely, then remove the provisioning copy. The web panel login is separate from the XMPP account. New hosts use a nonsecret initial configuration view at `/etc/xmpp-admin-public/ejabberd.yml`; maintain it manually when changing policy. Use an SSH tunnel or the existing HTTPS nginx guide to access the panel.

## Health and Push

```bash
bash setup.sh --doctor
sudo cat /var/lib/librespan-push/vapid_public.key
```

Configure LibreSpan with the component JID (default `push.<domain>`) and public VAPID key. The gateway uses the FCM endpoint allowlist by default. External UnifiedPush requires a reviewed endpoint allowlist and tests. It is not automatically Google-free.

When both modules are selected, the timer `librespan-push-status.timer` exports a bounded aggregate snapshot once per minute. The existing Health page shows the gateway service, enabled registrations, queued entries and accepted/failed retained entries; technical details show the public JID/key. These are not lifetime counters or Android delivery receipts. Stale or unreadable data is unavailable, not a false zero. The panel receives only access to the status-only group, not the gateway database, private keys, endpoints or subscriber identifiers. The exporter runs under the gateway UID with read-only SQL; SQLite may create transient WAL/SHM bookkeeping files.

Before exposing any new setup, test XMPP sign-in, MUC/MAM, invitations, upload, API scope, background/Doze Push and recovery. See [SECURITY.md](../SECURITY.md). Do not publish credentials, certificates' private keys, state or backups.

## Tests

```bash
python3 -m unittest discover -s tests/stack -v  # PyYAML needed
(cd push-gateway && python3 scripts/release_manifest.py)
go test ./...
```

The root `install.sh` continues to install only the existing Go panel. The independent gateway installer is `push-gateway/install.sh`. These components can run separately and do not depend on the web panel at runtime. Coturn and general component upgrades are deferred; the standalone monitoring mode only upgrades the panel binary.
