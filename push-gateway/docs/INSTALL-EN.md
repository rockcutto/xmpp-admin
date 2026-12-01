# Deploy a self-hosted LibreSpan Push Gateway

> Deployment candidate. Use a new disposable test host. Do not run this installer over an existing gateway. See the [release checklist](RELEASE-CHECKLIST.md) before production use.

## 1. Prerequisites

A working ejabberd server with XEP-0357 support; Linux with systemd; Python 3.12+ with `venv`; OpenSSL; CA certificates and standard Linux account/install tools. For Debian/Ubuntu releases which provide Python 3.12:

```sh
sudo apt update
sudo apt install python3.12 python3.12-venv openssl ca-certificates git unzip
```

If these packages are unavailable, install a supported Python from a trusted source; do not replace the OS Python. Set `PYTHON` to select the interpreter. The installer needs package-index access and the running gateway needs outbound HTTPS access to explicitly allowed Web Push hosts. No public inbound HTTP/HTTPS endpoint is required for the gateway itself. Port 5347 must be free on loopback.

Replace `example.org` with your XMPP account domain and `push.example.org` with your component JID. Do not add the component as another XMPP account vhost.

## 2. Install and initialize fresh state

For current integration testing, clone the repository's `main` branch as an ordinary user. For repeatable deployment, use a maintainer-published signed release tag or pin an immutable reviewed commit. Review the source and verify the full commit hash before using sudo. Do not pipe a downloaded script to a root shell.

```sh
git clone --branch main https://github.com/rockcutto/xmpp-admin.git
cd xmpp-admin/push-gateway
sh install.sh --verify-only
# Review install.sh and docs/INSTALL-EN.md before using sudo.
sudo sh install.sh example.org
```

The release ZIP is an alternative: verify its external SHA-256, extract it, then use the same `sh install.sh --verify-only` and install command. `SHA256SUMS` covers the deployable inventory, not mutable documentation. A checksum stored in the same repository establishes consistency, not publisher authenticity. Prefer a signed release tag and verify its trusted signing key, or compare the full commit hash with a separately trusted release announcement. If Python 3.13 is installed instead, use `PYTHON=python3.13 sh install.sh --verify-only` and `sudo env PYTHON=python3.13 sh install.sh example.org`.

An optional second argument specifies a different component hostname. The script creates the dedicated non-root service account, root-owned code and virtual environment, installs dependencies, runs offline tests as the service user, initializes SQLite and VAPID, validates the configuration and installs a systemd unit. It refuses to overwrite an existing account or installation path. A partial failure leaves created state for diagnosis; do not blindly delete it or rerun over it. Use a clean test VM if necessary.

| Path | Purpose |
| --- | --- |
| `/opt/librespan-push` | Code, tests, venv, installed VERSION |
| `/etc/librespan-push.env` | Settings and component secret (0640, root:librespan-push) |
| `/var/lib/librespan-push` | SQLite and VAPID files (0700, service account) |
| `/etc/systemd/system/librespan-push.service` | systemd unit |

The installer does **not** start the service or modify ejabberd, DNS or the firewall. Use `sudoedit /etc/librespan-push.env` locally to obtain the generated shared secret for ejabberd. Never publish that file or pass the secret on a command line.

## 3. Configure ejabberd

Back up your actual `ejabberd.yml`. Add the following entry to the existing `listen:` list:

```yaml
  - port: 5347
    ip: "127.0.0.1"
    module: ejabberd_service
    check_from: true
    hosts:
      "push.example.org":
        password: "REPLACE_WITH_RANDOM_HEX_SECRET"
```

Match `LPUSH_JID` and `LPUSH_SECRET` exactly. Do not duplicate the top-level list or expose port 5347 publicly.

In the existing `modules:` mapping, configure or review:

```yaml
  mod_push:
    include_sender: false
    include_body: false
    notify_on: all
  mod_push_keepalive:
    wake_on_start: false
    wake_on_timeout: true
  mod_stream_mgmt:
    resend_on_timeout: if_offline
```

`mod_push` is required. The stream management and keepalive example reflects the pilot settings; merge and review existing module options instead of overwriting them. Consult the [ejabberd module documentation](https://docs.ejabberd.im/admin/configuration/modules/) and [listener options](https://docs.ejabberd.im/admin/configuration/listen-options/).

Validate the configuration using the facilities provided by your ejabberd version, then apply it:

```sh
sudo ejabberdctl reload_config
sudo ss -lntp | grep ':5347'
```

Use the actual control binary and service user for non-package installations. Restore your backup if reload fails. Never disable `check_from` or federation TLS verification to make the test pass.

## 4. Start and inspect the gateway

```sh
sudo systemctl enable --now librespan-push.service
sudo systemctl status librespan-push.service --no-pager
sudo journalctl -u librespan-push -n 50 --no-pager
```

Expected entries include `XMPP push component authenticated` and `XMPP component connected and worker running`. Component authentication alone does not establish phone delivery. Do not connect two instances using the same component JID at once.

## 5. Connect LibreSpan 0.9.5

Read the public VAPID key:

```sh
sudo cat /var/lib/librespan-push/vapid_public.key
```

In the account's Push settings, enter `push.example.org` (an XMPP JID, not an HTTPS URL) and the public VAPID key. Choose the embedded Google FCM transport or a compatible external UnifiedPush distributor, then apply/connect. Check that the server confirms the subscription. Allow Android notifications and review vendor background/battery restrictions if needed.

The initial endpoint allowlist is `fcm.googleapis.com` only. For an external distributor, explicitly add the exact trusted public HTTPS endpoint hostname to the comma-separated `LPUSH_ENDPOINT_HOSTS` and restart the service. No wildcards, private addresses or arbitrary third-party hosts. Each distributor must be tested separately. Selecting an external distributor is necessary if you want to avoid Google FCM; hosting the gateway alone does not remove that dependency.

## 6. Test end-to-end

```sh
sudo journalctl -fu librespan-push --no-pager
```

After switching off the screen, send a message from another account. Look for `IQ_RECEIVED kind=pubsub`, `PUBLISH_QUEUED inserted=yes`, and `WEBPUSH_RESULT outcome=accepted http=201` (or another successful HTTP status). A 2xx status only means provider acceptance. Verify actual notification arrival and regular XMPP message retrieval. Repeat after idle, switching Wi-Fi/mobile data, disabling and reconnecting Push. An already-live XMPP connection may receive messages without a push event. Force-stopping Android apps is not a normal background/Doze test.

## 7. Other XMPP domains

The default permits only the explicitly configured account domain. `LPUSH_ACCOUNT_DOMAINS` may list additional exact domains. Cross-domain use requires correct DNS/S2S routing, TLS and authenticated-domain enforcement by the router (typically TCP 5269). It does not require public port 5347. Stop the service and revoke affected registrations before removing a domain; account for already queued jobs. This candidate is not an unrestricted public multi-tenant relay.

## 8. Backup, rollback, upgrades

Stop the service before backing up the complete state directory and configuration to protected storage. Keep the DB, VAPID key pair and settings together. Losing the private VAPID key requires reconnecting affected subscriptions. Never publish backups.

```sh
sudo systemctl disable --now librespan-push.service
```

This stops the gateway without deleting state. Restore and reload the original ejabberd configuration if reverting its listener/module changes. Upgrading from an earlier pilot requires an independently tested migration; do not use the fresh installer or remove the database or VAPID keys. See [SECURITY.md](../SECURITY.md).
