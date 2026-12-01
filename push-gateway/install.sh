#!/bin/sh
# Fresh installation from a tagged Git checkout or release archive.
# Does not modify ejabberd, firewall or DNS, or start services.
set -eu
umask 022
BASE=/opt/librespan-push
STATE=/var/lib/librespan-push
ENV=/etc/librespan-push.env
UNIT=/etc/systemd/system/librespan-push.service
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PYTHON=${PYTHON:-python3.12}
if [ "${1:-}" = --verify-only ] && [ "$#" -eq 1 ]; then
  exec "$PYTHON" "$HERE/scripts/release_manifest.py"
fi
if [ "$(id -u)" -ne 0 ] || [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
  echo 'Usage: sudo sh install.sh example.org [push.example.org]; or sh install.sh --verify-only' >&2; exit 2
fi
DOMAIN=$1
JID=${2:-push.$DOMAIN}
command -v "$PYTHON" >/dev/null
command -v systemctl >/dev/null
command -v openssl >/dev/null
# Validate names and Python before creating state. Reject shell/YAML metacharacters.
"$PYTHON" - "$DOMAIN" "$JID" <<'PY'
import re, sys
if sys.version_info[:2] < (3, 12):
    raise SystemExit('Python >= 3.12 required')
def valid(s):
    return len(s) <= 253 and '.' in s and any(c.isalpha() for c in s) and all(
        re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in s.split('.'))
if not all(valid(s) for s in sys.argv[1:]) or sys.argv[1] == sys.argv[2]:
    raise SystemExit('Expected distinct lowercase DNS names (ASCII/punycode)')
PY
for path in "$BASE" "$STATE" "$ENV" "$UNIT"; do
  if [ -e "$path" ] || [ -L "$path" ]; then
    echo "Existing path: $path. Fresh installation refused; use a clean test host." >&2
    exit 1
  fi
done
# Fail if the service identity is already present; avoid taking over an existing user.
if getent passwd librespan-push >/dev/null || getent group librespan-push >/dev/null; then
  echo 'Existing librespan-push account/group. Fresh installation refused.' >&2; exit 1
fi
if [ "${LPUSH_SKIP_MANIFEST_CHECK:-0}" != 0 ]; then
  echo 'Manifest check cannot be bypassed.' >&2; exit 1
fi
# Stage verified source bytes into a root-owned private directory before copying
# executable code or running pip/tests. Never run out of a writable Git checkout.
STAGE=$(mktemp -d /tmp/librespan-push-install.XXXXXXXX)
trap 'rm -rf -- "$STAGE"' EXIT
trap 'exit 1' HUP INT TERM
chmod 0700 "$STAGE"
"$PYTHON" "$HERE/scripts/release_manifest.py" --stage "$STAGE"
HERE=$STAGE
# Only root may change executable code; the service account owns only its state.
useradd --system --user-group --home-dir "$STATE" --no-create-home --shell /usr/sbin/nologin librespan-push
install -d -o root -g root -m 755 "$BASE" "$BASE/tests"
install -d -o librespan-push -g librespan-push -m 700 "$STATE"
for f in "$HERE"/src/*.py; do install -o root -g root -m 644 "$f" "$BASE/"; done
for f in "$HERE"/tests/test_*.py; do install -o root -g root -m 644 "$f" "$BASE/tests/"; done
install -o root -g root -m 644 "$HERE/requirements.txt" "$BASE/requirements.txt"
install -o root -g root -m 644 "$HERE/VERSION" "$BASE/VERSION"
"$PYTHON" -m venv "$BASE/.venv"
"$BASE/.venv/bin/python" -m pip install --only-binary=:all: -r "$BASE/requirements.txt"
"$BASE/.venv/bin/python" -m pip check
# Tests and initialization use the unprivileged service identity.
(cd "$BASE" && runuser -u librespan-push -- env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$BASE:$BASE/tests" "$BASE/.venv/bin/python" -m unittest discover -s tests -q)
runuser -u librespan-push -- "$BASE/.venv/bin/python" "$BASE/push_init.py" --state-dir "$STATE"
# Generate the shared secret locally. Do not output it in logs or on stdout.
secret=$(openssl rand -hex 32)
(umask 077; set -C; cat > "$ENV" <<EOF
LPUSH_JID=$JID
LPUSH_SECRET=$secret
LPUSH_HOST=127.0.0.1
LPUSH_PORT=5347
LPUSH_ACCOUNT_DOMAINS=$DOMAIN
LPUSH_VAPID_SUBJECT=https://$DOMAIN
LPUSH_ENDPOINT_HOSTS=fcm.googleapis.com
EOF
)
unset secret
chown root:librespan-push "$ENV"
chmod 0640 "$ENV"
runuser -u librespan-push -- "$BASE/.venv/bin/python" "$BASE/push_preflight.py"
runuser -u librespan-push -- sh -c 'set -a; . /etc/librespan-push.env; set +a; exec /opt/librespan-push/.venv/bin/python /opt/librespan-push/push_run.py --check-config'
install -o root -g root -m 644 "$HERE/systemd/librespan-push.service" "$UNIT"
systemctl daemon-reload
printf '\nInstalled (NOT started). Configure ejabberd using docs/INSTALL-EN.md or docs/INSTALL-RU.md.\n'
printf 'Read the generated component secret locally in %s. Never publish it.\n' "$ENV"
printf 'Public VAPID key: sudo cat %s/vapid_public.key\n' "$STATE"
