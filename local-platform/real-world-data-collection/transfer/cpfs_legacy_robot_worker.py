#!/usr/bin/env python3
"""Isolated legacy-robot receiver; preserve historical recordings and receipts.

Only ex001_robot7/381 prefixes are listed; historical keys are excluded. The original worker retains ownership
of destination locking, immutable transfer verification, signed receipts,
heartbeat and retry state. Only discovery and the writable index-cache location
are adapted in this dedicated process; no shared source modules are edited.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys

APPROVED_DEST = Path('/opt/vln-data/SHARE/flash/vln-recordings-legacy')
LEGACY_DEST = Path('/opt/vln-data/USERS/flash/vln-recordings')
APPROVED_WORKSPACE = Path('/opt/vln-workspace')
EXISTING_PIPELINE = Path('/opt/vln-data/USERS/flash/vln-pipeline')
ALLOWED_ROBOTS = ('ex001_robot7', '381')
CREDENTIAL_KEYS = ('MINIO_ENDPOINT', 'MINIO_ACCESS_KEY', 'MINIO_SECRET_KEY',
                   'MINIO_SECURE', 'MINIO_REGION', 'MINIO_BUCKET', 'MINIO_PREFIX')


def restricted_discovery(discover, robots, excluded=(), legacy_root=None):
    """Enforce per-robot LIST calls, including if upstream discovery changes."""
    robots = tuple(dict.fromkeys(robots))
    if not robots or any(robot not in ALLOWED_ROBOTS for robot in robots):
        raise ValueError('Only robot IDs ex001_robot7 and 381 are allowed')
    excluded = frozenset(excluded)
    legacy_root = Path(legacy_root).resolve() if legacy_root is not None else None

    def completed_keys(client, bucket, prefix, robot_id=None):
        if robot_id not in (None, ''):
            raise ValueError('Unexpected secondary robot filter')
        if not prefix or any(p in ('', '.', '..') for p in prefix.split('/')):
            raise ValueError('Invalid object prefix')
        seen = set()
        for robot in robots:
            base = prefix + '/raw/' + robot + '/'
            for key in discover(client, bucket, prefix, robot):
                tail = key[len(base):] if isinstance(key, str) and key.startswith(base) else ''
                parts = tail.split('/')
                if len(parts) != 2 or any(p in ('', '.', '..') for p in parts):
                    raise ValueError('Discovery returned a key outside the approved robot prefix')
                # Old final directories must remain the sole source of their
                # run IDs. Even failed historical work stays for separate repair.
                if key in excluded or (legacy_root is not None and (legacy_root / key[len(prefix) + 1:]).exists()):
                    continue
                if key not in seen:
                    seen.add(key)
                    yield key
    return completed_keys


def validate_locations(dest, state, cache):
    dest, state, cache = (Path(p).resolve() for p in (dest, state, cache))
    if dest != APPROVED_DEST.resolve():
        raise ValueError('Receiver destination must be the approved separate legacy SHARE root')
    workspace = APPROVED_WORKSPACE.resolve()
    for path in (state, cache):
        if path == workspace or not path.is_relative_to(workspace):
            raise ValueError('State and cache must be dedicated directories under /opt/vln-workspace')
        if path == dest or path.is_relative_to(dest) or dest.is_relative_to(path):
            raise ValueError('Mutable state/cache must be separate from raw recordings')
    if state == cache or state.is_relative_to(cache) or cache.is_relative_to(state):
        raise ValueError('State and timeline cache must use separate directories')
    return dest, state, cache


def validate_existing_state(state, prefix, robots):
    path = state / 'sessions.json'
    if not path.exists():
        return
    records = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(records, dict):
        raise ValueError('Existing receiver state is not a session mapping')
    allowed = tuple(prefix + '/raw/' + robot + '/' for robot in robots)
    if any(not isinstance(key, str) or not key.startswith(allowed) for key in records):
        raise ValueError('State contains another robot; use a separate new receiver state directory')


def make_indexer(timeline_root, timeline_cache, destination, robots):
    timeline_root, timeline_cache, destination = (Path(p).resolve() for p in
                                                  (timeline_root, timeline_cache, destination))
    def prepare(session, unused_timeline_root=None, timeout=1800):
        session = Path(session).resolve()
        try:
            parts = session.relative_to(destination).parts
        except ValueError:
            raise ValueError('Index source is outside the approved destination') from None
        if len(parts) != 4 or parts[0] != 'raw' or parts[1] not in robots:
            raise ValueError('Index source is not an approved robot recording')
        python = timeline_root / '.venv/bin/python'
        script = timeline_root / 'code/timeline_index.py'
        if not python.is_file() or not script.is_file():
            raise RuntimeError('timeline_runtime_unavailable')
        command = [str(python), str(script), '--root', str(destination),
                   '--session=' + session.name, '--cache', str(timeline_cache)]
        if os.name == 'posix':
            command = ['nice', '-n', '15', *command]
        timeline_cache.mkdir(parents=True, exist_ok=True)
        with (timeline_cache / 'auto_index.log').open('ab') as log:
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT,
                           check=True, timeout=timeout)
    return prepare


def verify_signing_keys(private, public):
    # Use the same secure key reader as the signer (0600, no symlinks).
    from cpfs_receipt import _key_bytes
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    signing = serialization.load_pem_private_key(_key_bytes(private, private=True), password=None)
    pinned = serialization.load_pem_public_key(_key_bytes(public))
    if not isinstance(signing, Ed25519PrivateKey) or not isinstance(pinned, Ed25519PublicKey):
        raise ValueError('Receipt keys must be Ed25519')
    export = lambda key: key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    if export(signing.public_key()) != export(pinned):
        raise ValueError('Existing CPFS receipt public/private keys do not match')


def load_worker(code):
    code = Path(code).resolve()
    sys.path.insert(0, str(code))
    spec = importlib.util.spec_from_file_location('_vln_legacy_pipeline', code / 'cpfs_pipeline_worker.py')
    if spec is None or spec.loader is None:
        raise RuntimeError('CPFS worker implementation unavailable')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dest', type=Path, default=APPROVED_DEST)
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--timeline-cache', type=Path, required=True)
    parser.add_argument('--timeline-root', type=Path, required=True)
    parser.add_argument('--pipeline-code', type=Path, default=EXISTING_PIPELINE / 'code')
    parser.add_argument('--credentials-json', type=Path, default=EXISTING_PIPELINE / 'credentials.json')
    parser.add_argument('--receipt-private-key', type=Path,
                        default=EXISTING_PIPELINE / 'keys/cpfs_receipt_ed25519.pem')
    parser.add_argument('--receipt-public-key', type=Path,
                        default=EXISTING_PIPELINE / 'keys/cpfs_receipt_ed25519.pub.pem')
    parser.add_argument('--robot-id', action='append', choices=ALLOWED_ROBOTS)
    parser.add_argument('--legacy-index', type=Path, required=True)
    parser.add_argument('--legacy-root', type=Path, default=LEGACY_DEST)
    parser.add_argument('--poll', type=float, default=8)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args(argv)
    if not math.isfinite(args.poll) or args.poll < 1:
        parser.error('--poll must be finite and at least 1 second')
    dest, state, cache = validate_locations(args.dest, args.state_dir, args.timeline_cache)
    robots = tuple(dict.fromkeys(args.robot_id or ALLOWED_ROBOTS))
    credential_path = args.credentials_json
    if credential_path.is_symlink() or not credential_path.is_file():
        raise ValueError('Credentials must be a regular non-symlink file')
    if os.name == 'posix' and credential_path.stat().st_mode & 0o077:
        raise PermissionError('Credentials must have mode 0600 or stricter')
    credentials = json.loads(credential_path.read_text(encoding='utf-8'))
    if not all(credentials.get(key) for key in ('MINIO_ENDPOINT', 'MINIO_ACCESS_KEY', 'MINIO_SECRET_KEY')):
        raise ValueError('Missing MinIO credentials')
    prefix = str(credentials.get('MINIO_PREFIX', 'vln-recordings')).strip('/')
    if not prefix or any(part in ('', '.', '..') for part in prefix.split('/')):
        raise ValueError('Invalid configured MinIO prefix')
    validate_existing_state(state, prefix, robots)
    if args.legacy_root.resolve() != LEGACY_DEST.resolve():
        raise ValueError('Historical recording root may not change')
    legacy_index = args.legacy_index
    if legacy_index.is_symlink() or not legacy_index.is_file() or not legacy_index.resolve().is_relative_to(state / 'audit'):
        raise ValueError('Historical index must be a preserved regular file inside state/audit')
    if legacy_index.stat().st_size > 16 * 1024 * 1024:
        raise ValueError('Historical index exceeds the expected bound')
    historical = json.loads(legacy_index.read_text(encoding='utf-8'))
    if not isinstance(historical, dict):
        raise ValueError('Historical index must be a session mapping')
    bases = tuple(prefix + '/raw/' + robot + '/' for robot in ALLOWED_ROBOTS)
    if any(not isinstance(key, str) or not key.startswith(bases) or len(key.split('/')) != len(prefix.split('/')) + 4 for key in historical):
        raise ValueError('Historical index contains a foreign or malformed session')
    worker = load_worker(args.pipeline_code)
    verify_signing_keys(args.receipt_private_key, args.receipt_public_key)
    original_discovery, original_indexer = worker.completed_keys, worker.prepare_raw_timeline
    worker.completed_keys = restricted_discovery(original_discovery, robots, historical, args.legacy_root)
    worker.prepare_raw_timeline = make_indexer(args.timeline_root, cache, dest, robots)
    forwarded = [str(args.pipeline_code / 'cpfs_pipeline_worker.py'), '--dest', str(dest),
                 '--state-dir', str(state), '--robot-id=', '--prefix', prefix,
                 '--bucket', str(credentials.get('MINIO_BUCKET', 'vln-test')),
                 '--receipt-private-key', str(args.receipt_private_key),
                 '--timeline-root', str(args.timeline_root), '--poll', str(args.poll)]
    if args.once:
        forwarded.append('--once')
    previous_argv = sys.argv
    previous_env = {key: os.environ.get(key) for key in (*CREDENTIAL_KEYS, 'VLN_RECORDING_SOURCES_CONFIG')}
    try:
        for key in CREDENTIAL_KEYS:
            if key in credentials:
                os.environ[key] = str(credentials[key])
            else:
                os.environ.pop(key, None)
        os.environ.pop('VLN_RECORDING_SOURCES_CONFIG', None)
        sys.argv = forwarded
        print(f'Preserving {len(historical)} historical session states; they will not be resynced.', flush=True)
        print('CPFS receiver enabled for robots: ' + ', '.join(robots), flush=True)
        worker.main()
    finally:
        sys.argv = previous_argv
        worker.completed_keys, worker.prepare_raw_timeline = original_discovery, original_indexer
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == '__main__':
    main()
