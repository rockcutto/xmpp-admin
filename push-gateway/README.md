# LibreSpan Push Gateway

**Self-hosted XMPP-to-Web Push gateway for LibreSpan 0.9.5.**

Status: **deployment candidate / offline-tested, not a production release**. Reconstructed from the November 11, 2026 gateway stages v0.1–v0.7; public configuration and selected 0.9.5 protocol fixes are integrated. It is not a byte-for-byte export of the deployed server. A new live deployment and independent security review remain required.

## Why run your own gateway?

Run the XMPP push application server under your own administration rather than relying on a gateway operated by the app developer. The gateway receives XEP-0357 events via a local ejabberd XEP-0114 component, durably queues a generic wake-up, then sends it using encrypted Web Push. LibreSpan reconnects to its XMPP server to retrieve messages.

```mermaid
flowchart TD
  A[XMPP server / ejabberd XEP-0357] -->|local XEP-0114| B[LibreSpan Push Gateway]
  B --> C[Durable SQLite queue]
  C -->|Encrypted Web Push| D[Embedded FCM or external UnifiedPush]
  D --> E[LibreSpan on Android]
  E -->|Reconnect and sync| A
```

Self-hosting the gateway does **not** make FCM self-hosted. For a Google-independent transport, use a compatible external UnifiedPush distributor and a supported, explicitly allowed Web Push endpoint. The installer initially allows only the FCM endpoint host. Message text and attachments are not included in the wake-up payload. The gateway still holds subscription metadata.

## Install from GitHub

For current integration testing, clone the repository's `main` branch. For repeatable deployment, prefer a maintainer-published signed release tag or pin an immutable reviewed commit. This gateway remains a deployment candidate, not a stable release. On a clean Debian/Ubuntu host with existing ejabberd, systemd and Python 3.12 available:

```sh
sudo apt update
sudo apt install git python3.12 python3.12-venv openssl ca-certificates
git clone --branch main https://github.com/rockcutto/xmpp-admin.git
cd xmpp-admin/push-gateway
sh install.sh --verify-only
# Review install.sh and docs/INSTALL-EN.md before using sudo.
sudo sh install.sh example.org
```

Replace `example.org` with the account domain. Set `PYTHON` explicitly if using another supported interpreter. The repository is public; the gateway remains a release candidate until its license, release tag and live deployment checks are confirmed. After installation, manually configure the local ejabberd component as described below, then start the service. No upgrade or migration of an existing gateway is performed.

## Installation guides

- [English installation guide](docs/INSTALL-EN.md)
- [Инструкция на русском](docs/INSTALL-RU.md)
- [Protocol and design](docs/PROTOCOL.md)
- [Security and limitations](SECURITY.md)
- [Release checklist](docs/RELEASE-CHECKLIST.md)
- [Publish the installable repository](docs/PUBLISH.md)
- [Provenance and validation](docs/VALIDATION.md)

Linux, systemd, Python 3.12+, existing ejabberd with XEP-0357. The original pilot used ejabberd 26.09, Python 3.12, slixmpp 1.17.0, pywebpush 2.5.0. Use a disposable test VPS before production deployment.

The fresh-install script generates local state and keys, installs the service without starting it, and **never modifies ejabberd**. You must configure the local XEP-0114 listener and explicitly start the gateway yourself. Do not run it over an existing gateway installation.

The package includes no credentials, live subscription databases, private keys or production configuration.

## License

Proposed: GPL-3.0-only, matching the LibreSpan client. The repository owner must confirm the server source licensing and rename `LICENSE.proposed-GPL-3.0-only` to `LICENSE` before public distribution. Python dependencies have their own licenses and are not bundled in this archive.

Client: https://github.com/rockcutto/librespan
