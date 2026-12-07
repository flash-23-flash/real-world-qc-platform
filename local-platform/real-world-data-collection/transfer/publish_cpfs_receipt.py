"""CPFS-only signer: freshly verified immutable raw payload -> signed receipt.

The private key never leaves the development server. Progress is informational;
only _CPFS_VERIFIED.json with a pinned Ed25519 signature authorizes source cleanup.
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import time

from pipeline_common import atomic_json, now
from sync_cpfs_session import get_small, safe_relative, validate_manifest, verify_episode, verify_files


class RemoteProgress:
    def __init__(self, client, bucket, key, interval=3):
        self.client, self.bucket, self.key = client, bucket, key
        self.interval, self.last = interval, 0.0

    def __call__(self, phase, count=0, total=0, current_file='', force=False, **extra):
        tick = time.monotonic()
        if not force and tick - self.last < self.interval:
            return
        payload = {'schema_version': 'vln-cpfs-progress-1', 'state': phase,
                   'updated_at': now(), 'remote_root': self.key, 'total_bytes': total,
                   'downloaded_bytes': count if phase == 'cpfs_downloading' else None,
                   'verified_bytes': count if phase == 'cpfs_verifying' else None,
                   'current_file': current_file, **extra}
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        self.client.put_object(self.bucket, self.key + '/_CPFS_STATUS.json',
                               io.BytesIO(body), len(body), content_type='application/json')
        self.last = tick


def publish_receipt(client, bucket, key, prefix, dest, private_key_path, progress=None):
    """Do not call for a legacy manifest: raw-first is an explicit opt-in contract."""
    from cpfs_receipt import sign_receipt
    key, prefix = safe_relative(key).as_posix(), safe_relative(prefix).as_posix()
    if not key.startswith(prefix + '/raw/'):
        raise ValueError('receipt key outside raw namespace')
    relative = safe_relative(key[len(prefix) + 1:])
    if len(relative.parts) != 4:
        raise ValueError('invalid receipt session identity')
    dest = Path(dest).resolve()
    final = dest.joinpath(*relative.parts)
    final.resolve().relative_to(dest)
    if final.is_symlink() or (final / '.SYNC_IN_PROGRESS').exists():
        raise ValueError('unpublished or symlink session')
    marker_bytes = get_small(client, bucket, key + '/_SUCCESS')
    manifest_bytes = get_small(client, bucket, key + '/manifest.json')
    manifest, rows = validate_manifest(marker_bytes, manifest_bytes)
    if manifest.get('contract') != 'vln-raw-first-1':
        raise ValueError('legacy session cannot authorize automatic cleanup')
    if manifest.get('episode_id') != relative.name or manifest.get('robot_id') != relative.parts[1] or manifest.get('upload', {}).get('remote_root') != key:
        raise ValueError('receipt/manifest identity mismatch')
    if (final / 'manifest.json').read_bytes() != manifest_bytes or (final / '_SUCCESS').read_bytes() != marker_bytes:
        raise ValueError('CPFS and source manifest differ')
    ready = json.loads((final / 'CPFS_READY').read_text(encoding='utf-8'))
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    if ready.get('verified') is not True or ready.get('manifest_sha256') != manifest_sha:
        raise ValueError('CPFS publication proof mismatch')
    total = sum(row['bytes'] for row in rows)
    verify_files(final, rows, (lambda n, p: progress('cpfs_verifying', n, total, p)) if progress else None)
    verify_episode(final, relative.parts[1], relative.name)
    if get_small(client, bucket, key + '/_SUCCESS') != marker_bytes or get_small(client, bucket, key + '/manifest.json') != manifest_bytes:
        raise ValueError('source manifest changed during receipt verification')
    payload = {'schema_version': 'vln-cpfs-verification-1', 'robot_id': relative.parts[1],
               'episode_id': relative.name, 'remote_root': key, 'manifest_sha256': manifest_sha,
               'file_count': len(rows), 'total_bytes': total, 'cpfs_destination': str(final),
               'verified_at': now()}
    signed = sign_receipt(payload, Path(private_key_path))
    # Persist the same receipt next to the verified copy for audit/recovery.
    atomic_json(final / 'CPFS_RECEIPT.json', signed)
    body = json.dumps(signed, ensure_ascii=False, sort_keys=True).encode('utf-8')
    client.put_object(bucket, key + '/_CPFS_VERIFIED.json', io.BytesIO(body), len(body), content_type='application/json')
    if progress:
        progress('cpfs_verified', total, total, force=True)
    return signed
