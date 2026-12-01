"""Attach aggregate Push monitoring to a running native XMPP Admin installation.

No gateway installation, schema migration, ejabberdctl, APT or config rewrite.
Only the panel is restarted. The existing panel binary is backed up before swap.
"""
import base64
import fcntl
import grp
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
from urllib.parse import urlsplit


ADMIN = 'xmpp-admin.service'
GATEWAY = 'librespan-push.service'
EXPORTER = 'librespan-push-status.service'
TIMER = 'librespan-push-status.timer'
GROUP = 'xmpp-stack-status'
BIN = Path('/usr/local/bin/xmpp-admin')
ENV = Path('/etc/xmpp-admin/xmpp-admin.env')
STATUS = Path('/var/lib/librespan-push-status/status.json')
PYTHON = '/usr/bin/python3'
BACKUPS = Path('/var/backups')
LOCK = Path('/run/xmpp-admin-push-status.lock')


class MonitorError(Exception):
    pass


def need(ok, message):
    if not ok:
        raise MonitorError(message)


def run(*args, capture=False, check=True, timeout=None, env=None):
    # Never expose captured environments or HTTP response bodies in errors.
    return subprocess.run([str(a) for a in args], check=check, text=True,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None,
                          timeout=timeout, env=env)


def unit_value(unit, prop):
    return run('systemctl', 'show', '-p', prop, '--value', unit,
               capture=True, timeout=5).stdout.strip()


def active(unit):
    return run('systemctl', 'is-active', '--quiet', unit,
               capture=True, check=False, timeout=5).returncode == 0


def secure_regular(path):
    # Do not follow symlinks or overwrite an unrelated/user-writable executable.
    s = path.lstat()
    return stat.S_ISREG(s.st_mode) and s.st_uid == 0 and s.st_gid == 0 and not s.st_mode & 0o022


def panel_pid():
    need(active(ADMIN) and unit_value(ADMIN, 'User') == 'xmpp-admin',
         'Expected running native xmpp-admin.service as xmpp-admin')
    pid = unit_value(ADMIN, 'MainPID')
    need(pid.isdecimal() and int(pid) > 1, 'Panel has no active main process')
    proc = Path('/proc') / pid
    need(os.path.samefile(proc / 'exe', BIN), 'Running panel is not the installed standard binary')
    return proc


def probe_url(listen, base):
    # Probe the existing local HTTP listener, not nginx or a remote host.
    listen = listen.strip() or '127.0.0.1:8090'
    try:
        parsed = urlsplit('http://' + listen)
        port = parsed.port
    except ValueError:
        raise MonitorError('Unsupported panel listen address') from None
    need(port and not (parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment),
         'Unsupported panel listen address')
    host = parsed.hostname
    need(host in (None, 'localhost', '127.0.0.1', '0.0.0.0', '::', '::1'),
         'Monitoring setup requires a locally reachable loopback/wildcard panel listener')
    host = '[::1]' if host in ('::', '::1') else ('localhost' if host == 'localhost' else '127.0.0.1')
    base = base.strip().strip('/')
    need(not base or all(re.fullmatch(r'[A-Za-z0-9._~-]+', p) and p not in ('.', '..')
                         for p in base.split('/')), 'Unsupported panel URL prefix')
    return 'http://{}:{}{}'.format(host, port, '/' + base if base else '')


def current_probe_url(proc):
    # Read only the two relevant values from the running process. Never source
    # the systemd environment file as shell code or expose its credentials.
    values = {}
    for entry in (proc / 'environ').read_bytes().split(b'\0'):
        key, sep, value = entry.partition(b'=')
        if sep and key in (b'ADMIN_LISTEN', b'ADMIN_BASE_PATH'):
            values[key] = value.decode('utf-8')
    return probe_url(values.get(b'ADMIN_LISTEN', ''), values.get(b'ADMIN_BASE_PATH', ''))


def probes(url):
    for endpoint in ('healthz', 'readyz'):
        p = run('curl', '--disable', '--noproxy', '*', '--silent', '--fail', '--max-time', '3',
                url + '/' + endpoint, capture=True, check=False, timeout=5)
        if p.returncode != 0:
            return False
        try:
            if json.loads(p.stdout) != {'ok': True}:
                return False
        except ValueError:
            return False
    return True


def group_loaded(proc):
    gid = str(grp.getgrnam(GROUP).gr_gid)
    fields = dict(line.split(':', 1) for line in (proc / 'status').read_text().splitlines() if ':' in line)
    return gid in fields.get('Groups', '').split() or gid in fields.get('Gid', '').split()[1:2]


def atomic_copy(source, target, mode):
    # Temporary file resides on the destination filesystem. Executable switch
    # is atomic; already running processes retain their previous inode.
    fd, tmp = tempfile.mkstemp(prefix='.' + target.name + '.', dir=str(target.parent))
    try:
        with os.fdopen(fd, 'wb') as dest, source.open('rb') as src:
            shutil.copyfileobj(src, dest)
            if os.geteuid() == 0:
                os.fchown(dest.fileno(), 0, 0)
            os.fchmod(dest.fileno(), mode)
            dest.flush()
            os.fsync(dest.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def exporter_files(root):
    return [(root / 'scripts/push_status.py', Path('/usr/local/lib/xmpp-stack/push_status.py')),
            (root / 'deploy/stack' / EXPORTER, Path('/etc/systemd/system') / EXPORTER),
            (root / 'deploy/stack' / TIMER, Path('/etc/systemd/system') / TIMER)]


def check_exporter_files(files):
    # Repeat installation of the same exporter is safe. Refuse custom/other
    # versions rather than silently replacing running monitoring units.
    for source, target in files:
        need(source.is_file(), 'Monitoring source missing')
        if target.exists() or target.is_symlink():
            need(secure_regular(target) and target.read_bytes() == source.read_bytes(),
                 'Existing monitoring file differs; review manually: ' + str(target))


def check_snapshot(data):
    need(isinstance(data, dict) and type(data.get('version')) is int and data.get('version') == 1 and data.get('available') is True
         and data.get('service') == 'active', 'Push status unavailable, inactive or incompatible')
    fields = {'version', 'generated_at', 'service', 'available', 'jid', 'vapid_public_key',
              'active_subscriptions', 'queued', 'sent_retained', 'failed_retained',
              'expired_retained', 'gone_retained'}
    need(set(data) == fields, 'Unexpected Push status fields')
    jid, key = data.get('jid'), data.get('vapid_public_key')
    need(isinstance(jid, str) and re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,251}[a-z0-9]', jid),
         'Invalid Push component identity')
    need(isinstance(key, str) and re.fullmatch(r'[A-Za-z0-9_-]{87}', key),
         'Invalid public VAPID key')
    raw = base64.urlsafe_b64decode(key + '=')
    need(len(raw) == 65 and raw[0] == 4, 'Invalid public VAPID key')
    timestamp = data.get('generated_at')
    need(type(timestamp) is int and -30 <= time.time() - timestamp <= 180,
         'Push status snapshot is stale')
    for field in ('active_subscriptions', 'queued', 'sent_retained', 'failed_retained',
                  'expired_retained', 'gone_retained'):
        need(type(data.get(field)) is int and data[field] >= 0, 'Invalid Push status counter')


def compatible(source, work):
    # An ordinary service user may not traverse the administrator's checkout.
    # Stage only the reviewed, nonsecret exporter script in a root-owned dir.
    stage = work / 'push_status.py'
    shutil.copyfile(source, stage)
    stage.chmod(0o644)
    code = ('import json,runpy,sys; m=runpy.run_path(sys.argv[1]); '
            'print(json.dumps(m["snapshot"](m["DB"],m["ENV"],m["KEY"],"active")))')
    p = run('runuser', '-u', 'librespan-push', '--', PYTHON, '-c', code, stage,
            capture=True, timeout=10)
    check_snapshot(json.loads(p.stdout))


def status_as_panel():
    # Verify the exact bounded status file using the panel identity. Never open
    # the gateway database as this user or change its permissions.
    code = ('import os,stat,sys; f=os.open(sys.argv[1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK); '
            'assert stat.S_ISREG(os.fstat(f).st_mode); sys.stdout.buffer.write(os.read(f,8193)); os.close(f)')
    p = run('runuser', '-u', 'xmpp-admin', '--', PYTHON, '-c', code, STATUS,
            capture=True, timeout=5)
    need(len(p.stdout.encode('utf-8')) <= 8192, 'Oversized Push snapshot')
    check_snapshot(json.loads(p.stdout))


def build(root, target):
    env = dict(os.environ, CGO_ENABLED='0', GOFLAGS='-mod=readonly', GOTOOLCHAIN='local',
               GOWORK='off', GOENV='off')
    for key in ('GOOS', 'GOARCH'):
        env.pop(key, None)
    # Bound parallelism on small VPS instances, show build progress.
    print('Testing panel sources...', flush=True)
    run('go', '-C', root, 'test', '-p', '2', './...', env=env)
    print('Building panel...', flush=True)
    run('go', '-C', root, 'build', '-p', '2', '-buildvcs=false', '-trimpath',
        '-ldflags=-s -w', '-o', target, '.', env=env)
    need(target.is_file() and os.access(target, os.X_OK), 'Panel build did not produce an executable')


def attach_exporter(files):
    # Existing broad group memberships are not removed by an additive operation.
    groups = run('id', '-nG', 'xmpp-admin', capture=True).stdout.split()
    if 'ejabberd' in groups or 'librespan-push' in groups:
        print('WARNING: review pre-existing ejabberd/librespan-push group access for the panel.')
    if run('getent', 'group', GROUP, capture=True, check=False).returncode != 0:
        run('groupadd', '--system', GROUP)
    if GROUP not in groups:
        run('usermod', '-a', '-G', GROUP, 'xmpp-admin')
    directory = Path('/usr/local/lib/xmpp-stack')
    if directory.exists() or directory.is_symlink():
        info = directory.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and info.st_gid == 0 and not info.st_mode & 0o022,
             'Existing exporter directory is not root-owned and protected')
    run('install', '-d', '-o', 'root', '-g', 'root', '-m', '0755', directory)
    check_exporter_files(files)
    for source, target in files:
        if not target.exists():
            atomic_copy(source, target, 0o644)
    run('systemctl', 'daemon-reload', timeout=15)
    run('systemctl', 'start', EXPORTER, timeout=20)
    status_as_panel()
    # Do not enable scheduled collection until the one-shot snapshot passes.
    run('systemctl', 'enable', '--now', TIMER, timeout=20)
    need(active(TIMER), 'Push status timer did not start')


def wait_panel(url, require_group):
    for _ in range(10):
        try:
            proc = panel_pid()
            if (not require_group or group_loaded(proc)) and probes(url):
                return True
        except (OSError, MonitorError, subprocess.SubprocessError):
            pass
        time.sleep(1)
    return False


def upgrade_panel(candidate, url):
    need(secure_regular(BIN), 'Panel binary must be root-owned and not group/world writable')
    proc = panel_pid()
    if candidate.read_bytes() == BIN.read_bytes() and group_loaded(proc) and probes(url):
        print('Panel already current; no restart needed.')
        return
    need(probes(url), 'Existing panel health/readiness changed; refusing replacement')
    backup = Path(tempfile.mkdtemp(prefix='xmpp-admin.', dir=str(BACKUPS))) / BIN.name
    shutil.copy2(BIN, backup)
    mode = stat.S_IMODE(BIN.stat().st_mode)
    print('Panel backup: ' + str(backup), flush=True)
    try:
        atomic_copy(candidate, BIN, mode)
        run('systemctl', 'restart', ADMIN, timeout=30)
        need(wait_panel(url, True), 'Updated panel failed health/readiness or status-group check')
        status_as_panel()
    except (Exception, KeyboardInterrupt):
        # Restore the old executable, never configuration or gateway state.
        print('Panel update failed; restoring backup.', flush=True)
        try:
            atomic_copy(backup, BIN, mode)
            run('systemctl', 'restart', ADMIN, timeout=30)
            need(wait_panel(url, False), 'Restored panel did not become ready')
        except (Exception, KeyboardInterrupt):
            raise MonitorError('Automatic rollback could not be verified; recover from ' + str(backup)) from None
        raise MonitorError('Panel rolled back successfully; monitoring files/group may remain. Inspect local logs.') from None


def apply(root):
    need(os.geteuid() == 0, 'Apply as root: sudo bash setup.sh --push-status --apply')
    need(Path('/run/systemd/system').is_dir(), 'Native systemd host required')
    for cmd in ('go', 'curl', 'systemctl', 'runuser', 'getent', 'groupadd', 'usermod', 'install'):
        need(shutil.which(cmd), 'Required tool missing: ' + cmd)
    fd = os.open(str(LOCK), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        s = os.fstat(fd)
        need(stat.S_ISREG(s.st_mode) and s.st_uid == 0 and not s.st_mode & 0o077,
             'Invalid monitoring setup lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MonitorError('Another monitoring setup is running') from None
        apply_locked(root)
    finally:
        os.close(fd)


def apply_locked(root):
    need(ENV.is_file() and secure_regular(BIN), 'Expected standard existing panel installation')
    need(active(GATEWAY) and unit_value(GATEWAY, 'User') == 'librespan-push',
         'Expected running native LibreSpan Push Gateway as librespan-push')
    url = current_probe_url(panel_pid())
    need(probes(url), 'Existing panel must pass local healthz and readyz before update')
    files = exporter_files(root)
    check_exporter_files(files)
    with tempfile.TemporaryDirectory(prefix='xmpp-monitor-') as td:
        work = Path(td)
        work.chmod(0o755)
        compatible(files[0][0], work)
        print('Existing Push schema and public identity: OK', flush=True)
        candidate = work / 'xmpp-admin.new'
        build(root, candidate)
        # Recheck the running panel and source identity before host changes.
        need(current_probe_url(panel_pid()) == url and probes(url) and active(GATEWAY),
             'Existing services changed during build; refusing to proceed')
        check_exporter_files(files)
        attach_exporter(files)
        need(active(GATEWAY), 'Gateway stopped before panel update; refusing replacement')
        upgrade_panel(candidate, url)
    need(active(GATEWAY) and active(TIMER), 'Gateway or status timer is not active')
    print('PUSH STATUS UPDATE OK: panel and exporter ready. No gateway or ejabberd restart.')
