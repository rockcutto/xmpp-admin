#!/usr/bin/env python3
"""Verify the deployable source inventory; optionally stage exact verified bytes.

This is a consistency check, not a signature or trust in the GitHub publisher.
README, license, CI and documentation are intentionally outside the install manifest.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = 'SHA256SUMS'
FIXED = ('VERSION', 'install.sh', 'requirements.txt',
         'scripts/release_manifest.py', 'scripts/test.sh',
         'systemd/librespan-push.service',
         'config/ejabberd.yml.example', 'config/librespan-push.env.example')
DIRECTORIES = {'src': re.compile(r'push_[a-z0-9_]+\.py'),
               'tests': re.compile(r'test_[a-z0-9_]+\.py')}
REQUIRED = {'src/push_run.py', 'src/push_init.py', 'src/push_preflight.py',
            'src/push_core.py', 'src/push_protocol.py', 'src/push_component.py',
            'src/push_delivery.py', 'src/push_gateway.py', 'src/push_worker.py'}


def regular(root: Path, rel: str) -> Path:
    path = root / rel
    for p in (path, *path.parents):
        if p == root:
            break
        if p.is_symlink():
            raise ValueError(f'Symlink not permitted: {rel}')
    if not path.is_file():
        raise ValueError(f'Missing regular file: {rel}')
    return path


def inventory(root: Path) -> list[str]:
    paths = set(FIXED)
    for directory, pattern in DIRECTORIES.items():
        folder = root / directory
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f'Invalid directory: {directory}')
        for entry in folder.iterdir():
            if entry.name == '__pycache__' and entry.is_dir() and not entry.is_symlink():
                continue
            if not pattern.fullmatch(entry.name) or not entry.is_file() or entry.is_symlink():
                raise ValueError(f'Unexpected deployable source entry: {directory}/{entry.name}')
            paths.add(f'{directory}/{entry.name}')
    if not REQUIRED.issubset(paths) or not any(p.startswith('tests/') for p in paths):
        raise ValueError('Required modules or tests missing')
    for rel in paths:
        regular(root, rel)
    return sorted(paths)


def generate(root: Path) -> None:
    paths = inventory(root)
    target = root / MANIFEST
    if target.is_symlink():
        raise ValueError('Manifest must not be a symlink')
    target.write_text(''.join(f'{hashlib.sha256(regular(root, rel).read_bytes()).hexdigest()}  ./{rel}\n'
                              for rel in paths), encoding='utf-8', newline='\n')


def verify(root: Path, stage: Path | None = None) -> str:
    paths = inventory(root)
    raw = regular(root, MANIFEST).read_bytes()
    hashes = {}
    for line in raw.decode('ascii').splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  \./([A-Za-z0-9_./-]+)', line)
        if not match or match[2] in hashes:
            raise ValueError('Malformed or duplicate manifest entry')
        hashes[match[2]] = match[1]
    if set(hashes) != set(paths):
        raise ValueError('Manifest and source inventory differ; use the complete tagged release')
    if stage is not None and (stage.is_symlink() or not stage.is_dir() or any(stage.iterdir())):
        raise ValueError('Stage must be a fresh empty directory')
    version = None
    for rel in paths:
        data = regular(root, rel).read_bytes()
        if hashlib.sha256(data).hexdigest() != hashes[rel]:
            raise ValueError(f'Checksum mismatch: {rel}')
        if rel == 'VERSION':
            version = data.decode('ascii').strip()
            if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:-rc\.[0-9]+)?', version):
                raise ValueError('Invalid release version')
        if stage is not None:
            path = stage / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as f:
                f.write(data)
    if stage is not None:
        (stage / MANIFEST).write_bytes(raw)
    return version


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--write', action='store_true', help='maintainer: regenerate manifest before tagging')
    mode.add_argument('--stage', type=Path, help='copy verified bytes into an empty private directory')
    parser.add_argument('--root', type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        if args.write:
            generate(args.root.resolve())
            print('Release manifest generated')
        else:
            version = verify(args.root.resolve(), args.stage)
            print(f'Release {version}: source manifest OK')
    except (OSError, ValueError, UnicodeError) as exc:
        print(f'Release verification failed: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
