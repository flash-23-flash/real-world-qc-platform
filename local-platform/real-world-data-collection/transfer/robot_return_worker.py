#!/usr/bin/env python3
"""Closed bag -> raw-first MinIO -> signed CPFS verification -> exact cleanup.

No robot-side derivation, archive duplication, or ROS control. An awaiting receipt
never blocks later sessions. Legacy runs are not automatically adopted.
"""
from __future__ import annotations

import argparse
import io
import json
import mimetypes
import os
from pathlib import Path
import signal
import sys
import threading
import time

from cpfs_receipt import verify_receipt
from pipeline_common import atomic_json, error_code, exclusive_lock, minio_client, now, read_json, sha256
from robot_archive_safety import (CONTRACT, checked_path, check_mcap_boundaries, closed_session,
                                  file_identity, hash_checked_file, payload_files, real_session)
from robot_verified_cleanup import receipt_expected, reclaim_locked
from sync_cpfs_session import get_small, safe_relative, validate_manifest

RECORDER_SCRIPTS = Path(__file__).resolve().parent / 'recorder_integrated' / 'scripts'
if str(RECORDER_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(RECORDER_SCRIPTS))


def session_key(session: Path, output: Path, prefix: str):
    _, relative = real_session(session, output)
    episode = closed_session(session, output)
    return safe_relative(prefix + '/raw/' + relative.as_posix()).as_posix(), episode


def freeze_manifest(session: Path, output: Path, prefix: str, progress=None):
    key, episode = session_key(session, output, prefix)
    manifest_path = session / 'manifest.json'
    if manifest_path.is_symlink():
        raise ValueError('symlinked frozen manifest')
    manifest = read_json(manifest_path)
    paths = list(payload_files(session))
    if len(paths) > 20000:
        raise ValueError('too many payload files for one bounded session')
    if manifest is not None and manifest.get('contract') != CONTRACT:
        raise ValueError('legacy frozen manifest is not eligible for automatic return')
    total = sum(path.stat().st_size for path, _ in paths)
    hashed_bytes = 0
    def hashed(count):
        nonlocal hashed_bytes
        hashed_bytes += count
        if progress:
            progress('hashing', hashed_bytes=hashed_bytes, total_bytes=total)
    if manifest is None:
        rows = []
        for _, relative in paths:
            identity, digest = hash_checked_file(session, relative, progress=hashed)
            rows.append({'path': relative, 'bytes': identity['size'], 'sha256': digest,
                         'source_stat': identity})
        check_mcap_boundaries(session, rows)
        closed_session(session, output)
        manifest = {'schema_version': 'vln-realworld-multimodal-0.1', 'contract': CONTRACT,
                    'episode_id': episode['episode_id'], 'robot_id': episode['robot_id'],
                    'created_at': now(), 'files': rows, 'upload': {'remote_root': key},
                    'robot_derivatives': False}
        atomic_json(manifest_path, manifest)
    if manifest.get('upload', {}).get('remote_root') != key:
        raise ValueError('frozen manifest identity mismatch')
    marker = {'episode_id': episode['episode_id'], 'manifest_sha256': sha256(manifest_path),
              'files': len(manifest['files']), 'contract': CONTRACT}
    validate_manifest(json.dumps(marker).encode(), manifest_path.read_bytes())
    if {relative for _, relative in paths} != {row['path'] for row in manifest['files']}:
        raise ValueError('payload set changed after freeze')
    for row in manifest['files']:
        if file_identity(checked_path(session, row['path'])) != row.get('source_stat'):
            raise ValueError('recording changed after manifest was frozen')
    return key, manifest, marker


class ByteProgress:
    """SDK calls update from upload threads; durable status is limited to 1 Hz."""
    def __init__(self, completed, total, completed_files, total_files, path, callback):
        self.completed, self.total = completed, total
        self.completed_files, self.total_files = completed_files, total_files
        self.path, self.callback = path, callback
        self.current, self.last = 0, 0.0
        self.lock = threading.Lock()

    def set_meta(self, **_):
        pass

    def update(self, length):
        with self.lock:
            self.current += length
            if self.callback and time.monotonic() - self.last >= 1:
                self.last = time.monotonic()
                self.callback('uploading', uploaded_bytes=min(self.total, self.completed + self.current),
                              total_bytes=self.total, uploaded_files=self.completed_files,
                              total_files=self.total_files, current_file=self.path)


def _missing(exc):
    return getattr(exc, 'code', '') in ('NoSuchKey', 'NoSuchObject', 'NoSuchBucket')


def _remote_matches(client, bucket, key, row):
    try:
        head = client.stat_object(bucket, key)
    except Exception as exc:
        if _missing(exc):
            return False
        raise
    metadata = {str(name).lower(): str(value) for name, value in (head.metadata or {}).items()}
    return head.size == row['bytes'] and metadata.get('x-amz-meta-vln-sha256') == row['sha256']


def upload(session: Path, output: Path, client, bucket: str, prefix: str, progress=None):
    key, manifest, marker = freeze_manifest(session, output, prefix, progress)
    total = sum(row['bytes'] for row in manifest['files'])
    completed = 0
    for index, row in enumerate(manifest['files']):
        path = checked_path(session, row['path'])
        _, digest = hash_checked_file(session, row['path'], row['source_stat'])
        if digest != row['sha256']:
            raise ValueError('recording changed before upload')
        object_key = key + '/' + row['path']
        if not _remote_matches(client, bucket, object_key, row):
            counter = ByteProgress(completed, total, index, len(manifest['files']), row['path'], progress)
            client.fput_object(bucket, object_key, str(path),
                               content_type=mimetypes.guess_type(path.name)[0] or 'application/octet-stream',
                               part_size=16 * 1024 * 1024, num_parallel_uploads=1,
                               metadata={'vln-sha256': row['sha256']}, progress=counter)
            if not _remote_matches(client, bucket, object_key, row):
                raise ValueError('uploaded object length or checksum metadata mismatch')
        if file_identity(path) != row['source_stat']:
            raise ValueError('recording changed during upload')
        completed += row['bytes']
        if progress:
            progress('uploading', uploaded_bytes=completed, total_bytes=total,
                     uploaded_files=index + 1, total_files=len(manifest['files']), current_file=row['path'])
    closed_session(session, output)
    if {relative for _, relative in payload_files(session)} != {row['path'] for row in manifest['files']}:
        raise ValueError('recording files appeared during upload')
    client.fput_object(bucket, key + '/manifest.json', str(session / 'manifest.json'), content_type='application/json')
    data = (json.dumps(marker, sort_keys=True) + '\n').encode()
    client.put_object(bucket, key + '/_SUCCESS', io.BytesIO(data), len(data), content_type='application/json')
    atomic_json(session / '_SUCCESS', marker)
    return key


def ready_sessions(output: Path):
    for marker in sorted(output.glob('*/*/*/LOCAL_READY')):
        session = marker.parent
        try:
            real_session(session, output)
            if marker.is_symlink() or read_json(marker, {}).get('return_contract') != CONTRACT:
                continue
            yield session
        except (OSError, ValueError):
            continue


def fetch_receipt(client, bucket, key, session, manifest, public_key):
    local = session / '_CPFS_VERIFIED.json'
    if local.is_symlink():
        raise ValueError('symlinked retained CPFS receipt')
    if local.is_file():
        envelope = read_json(local)
    else:
        try:
            envelope = json.loads(get_small(client, bucket, key + '/_CPFS_VERIFIED.json'))
        except Exception as exc:
            if _missing(exc):
                return None
            raise
    verify_receipt(envelope, public_key, receipt_expected(manifest, sha256(session / 'manifest.json')))
    atomic_json(local, envelope)
    return envelope


def cpfs_progress(client, bucket, key):
    try:
        payload = json.loads(get_small(client, bucket, key + '/_CPFS_STATUS.json'))
        if payload.get('schema_version') == 'vln-cpfs-progress-1' and payload.get('remote_root') == key:
            # Informational only: this unsigned status can never authorize deletion.
            allowed = ('state', 'total_bytes', 'downloaded_bytes', 'verified_bytes', 'current_file', 'updated_at')
            return {name: payload[name] for name in allowed if name in payload}
    except Exception:
        pass
    return None


def upload_needs_repair(session, client, bucket, key, manifest, previous):
    """Recover disappeared objects; never replace a conflicting committed marker."""
    local = session / '_SUCCESS'
    if not local.is_file():
        # A remote committed run may exist after a crash before writing the local
        # marker. Only adopt it when its immutable manifest binding is identical.
        expected = {'episode_id': manifest['episode_id'], 'manifest_sha256': sha256(session / 'manifest.json'),
                    'files': len(manifest['files']), 'contract': CONTRACT}
    else:
        if local.is_symlink():
            raise ValueError('symlinked upload completion marker')
        expected = read_json(local)
        validate_manifest(json.dumps(expected).encode(), (session / 'manifest.json').read_bytes())
    try:
        remote = json.loads(get_small(client, bucket, key + '/_SUCCESS'))
    except Exception as exc:
        if _missing(exc):
            return True, 0
        raise
    if remote != expected:
        raise ValueError('remote completed marker conflicts with this recording; not overwritten')
    if not local.exists():
        atomic_json(local, expected)
    checked_at = float(previous.get('remote_inventory_checked_at', 0))
    if time.time() - checked_at >= 60:
        for row in manifest['files']:
            if not _remote_matches(client, bucket, key + '/' + row['path'], row):
                return True, 0
        checked_at = time.time()
    return False, checked_at


def process(session, args, client, **kwargs):
    from recorder_runtime import SessionLease
    from robot_return_policy import hold_local_dagger
    if hold_local_dagger(session, args.output, Path(__file__).resolve().parent,
                         read_json=read_json, atomic_json=atomic_json,
                         lease_factory=SessionLease):
        return
    return _process_auto_return(session, args, client, **kwargs)


def _process_auto_return(session, args, client):
    status_path = session / 'return_status.json'
    previous = read_json(status_path, {})
    if previous.get('state') == 'cleaned' or previous.get('manual_review_required'):
        return
    if time.time() < previous.get('retry_after_epoch', 0):
        return
    from recorder_runtime import SessionLease
    lease = SessionLease(session)
    try:
        lease.acquire()
    except (OSError, BlockingIOError):
        return
    attempts = previous.get('attempts', 0) + 1
    last_write, current_state, latest = 0.0, None, {}
    def state(name, **extra):
        nonlocal last_write, current_state, latest
        latest.update(extra)
        if name == current_state and time.monotonic() - last_write < 1:
            return
        current_state, last_write = name, time.monotonic()
        atomic_json(status_path, {'state': name, 'updated_at': now(), 'attempts': attempts,
                                 'session_id': session.name, **latest})
    try:
        key, _ = session_key(session, args.output, args.prefix)
        manifest = read_json(session / 'manifest.json')
        # A journal can resume after signed payloads disappeared; never refreeze it.
        if not (session / 'cleanup_journal.json').exists():
            key, manifest, _ = freeze_manifest(session, args.output, args.prefix, state)
        if manifest is None or manifest.get('contract') != CONTRACT:
            raise ValueError('no trusted raw-first manifest')
        total = sum(row['bytes'] for row in manifest['files'])
        state('pending', total_bytes=total, total_files=len(manifest['files']), remote_key=key)
        envelope = fetch_receipt(client, args.bucket, key, session, manifest, args.cpfs_public_key)
        if envelope is None:
            repair, checked_at = upload_needs_repair(session, client, args.bucket, key, manifest, previous)
            if repair:
                upload(session, args.output, client, args.bucket, args.prefix, state)
                checked_at = time.time()
            state('awaiting_cpfs', uploaded_bytes=total, uploaded_files=len(manifest['files']),
                  remote_inventory_checked_at=checked_at,
                  cpfs_progress=cpfs_progress(client, args.bucket, key),
                  note='MinIO complete; awaiting independently signed CPFS verification')
            return
        state('cpfs_verified', uploaded_bytes=total, cpfs_destination=envelope['payload']['cpfs_destination'])
        result = reclaim_locked(session, args.output, manifest, envelope, args.cpfs_public_key, state)
        state('cleaned', **{name: value for name, value in result.items() if name != 'state'})
        print(now(), 'CLEANED_CPFS_VERIFIED', session.name, result['deleted_bytes'], flush=True)
    except ValueError as exc:
        state('error', error_code=error_code(exc), reason=str(exc)[:240], manual_review_required=True)
        print(now(), 'MANUAL_REVIEW', session.name, str(exc)[:240], flush=True)
    except Exception as exc:
        delay = min(300, 5 * 2 ** min(attempts, 6))
        state('retry_wait', error_code=error_code(exc), retry_after_epoch=time.time() + delay)
        print(now(), 'RETRY', session.name, error_code(exc), flush=True)
    finally:
        lease.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--poll', type=float, default=5)
    parser.add_argument('--bucket', default=os.environ.get('MINIO_BUCKET', 'vln-test'))
    parser.add_argument('--prefix', default=os.environ.get('MINIO_PREFIX', 'vln-recordings'))
    parser.add_argument('--cpfs-public-key', type=Path, default=os.environ.get('VLN_CPFS_RECEIPT_PUBLIC_KEY',
                        str(Path(__file__).parent / 'keys/cpfs_receipt_ed25519.pub.pem')))
    parser.add_argument('--derive-python', help=argparse.SUPPRESS)
    parser.add_argument('--derive-timeout', help=argparse.SUPPRESS)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.cpfs_public_key.is_symlink() or not args.cpfs_public_key.is_file():
        raise ValueError('provision a pinned Ed25519 CPFS public key before starting this worker')
    lock = exclusive_lock(args.output / '.return-worker.lock')
    client = minio_client()
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(now(), 'RAW_FIRST_WORKER_READY', flush=True)
    while not stopped:
        sessions = list(ready_sessions(args.output))
        sessions.sort(key=lambda session: 0 if (session / '_SUCCESS').is_file() else 1)
        for session in sessions:
            if stopped:
                break
            process(session, args, client)
        if args.once:
            break
        for _ in range(max(1, int(args.poll * 5))):
            if stopped:
                break
            time.sleep(.2)
    lock.close()


if __name__ == '__main__':
    main()
