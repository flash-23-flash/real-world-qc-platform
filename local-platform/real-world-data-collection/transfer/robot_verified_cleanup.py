"""Delete only signed, unchanged, closed payloads; keep durable recovery history."""
from __future__ import annotations

import hashlib
from pathlib import Path

from cpfs_receipt import canonical_json, verify_receipt
from pipeline_common import atomic_json, now, read_json, sha256
from robot_archive_safety import (CONTRACT, checked_path, closed_session, file_identity,
                                  hash_checked_file, payload_files, unlink_exact_file)


def receipt_expected(manifest: dict, manifest_digest: str):
    return {'schema_version': 'vln-cpfs-verification-1', 'robot_id': manifest['robot_id'],
            'episode_id': manifest['episode_id'], 'remote_root': manifest['upload']['remote_root'],
            'manifest_sha256': manifest_digest, 'file_count': len(manifest['files']),
            'total_bytes': sum(row['bytes'] for row in manifest['files'])}


def _read_state(path, default):
    if path.is_symlink():
        raise ValueError('symlinked local cleanup state')
    return read_json(path, default)


def reclaim_locked(session: Path, output: Path, manifest: dict, envelope: dict,
                   public_key: Path, progress=None):
    """Caller MUST hold session/.session.lock; production worker always does.

    Journal records intent before each exact unlink. A crash between unlink and
    completion can resume without broadening the signed whitelist.
    MinIO upload completion is deliberately not accepted as a cleanup boundary.
    """
    closed_session(session, output)
    if manifest.get('contract') != CONTRACT:
        raise ValueError('legacy manifest is not eligible for auto cleanup')
    manifest_path = session / 'manifest.json'
    if manifest_path.is_symlink() or _read_state(manifest_path, {}) != manifest:
        raise ValueError('cleanup manifest differs from frozen bytes')
    manifest_digest = sha256(manifest_path)
    receipt = verify_receipt(envelope, public_key, receipt_expected(manifest, manifest_digest))
    receipt_digest = hashlib.sha256(canonical_json(envelope)).hexdigest()
    rows = manifest['files']
    row_by_path = {row['path']: row for row in rows}
    if len(row_by_path) != len(rows):
        raise ValueError('duplicate cleanup manifest path')
    removable = {name for name in row_by_path if name.startswith(('raw/', 'derived/'))}
    if not removable:
        raise ValueError('cleanup manifest has no raw payload')
    journal_path = session / 'cleanup_journal.json'
    journal = _read_state(journal_path, None)
    binding = {'schema_version': 'vln-cleanup-journal-1', 'manifest_sha256': manifest_digest,
               'receipt_sha256': receipt_digest, 'episode_id': manifest['episode_id']}
    if journal is None:
        journal = {**binding, 'started_at': now(), 'state': 'verifying', 'files': {}}
        atomic_json(journal_path, journal)
    if any(journal.get(key) != value for key, value in binding.items()):
        raise ValueError('cleanup journal belongs to another verified copy')
    entries = journal.get('files', {})
    if not isinstance(entries, dict) or any(name not in removable for name in entries):
        raise ValueError('cleanup journal contains an unsigned path')
    missing_allowed = set()
    for name, entry in entries.items():
        if entry.get('state') not in ('pending_unlink', 'deleted') or entry.get('source_stat') != row_by_path[name]['source_stat']:
            raise ValueError('invalid cleanup journal entry')
        path = checked_path(session, name)
        if not path.exists():
            missing_allowed.add(name)
        elif entry['state'] == 'deleted':
            raise ValueError('deleted payload unexpectedly reappeared')
    actual = {name for _, name in payload_files(session)}
    if actual != set(row_by_path) - missing_allowed:
        raise ValueError('unexpected, changed, or missing payload; cleanup refused')
    verified_bytes = 0
    total = sum(item['bytes'] for item in rows)
    # Full reread before any new deletion, not just an object metadata comparison.
    for row in rows:
        if row['path'] in missing_allowed:
            continue
        def hashed(count):
            nonlocal verified_bytes
            verified_bytes += count
            if progress:
                progress('cleaning', verified_bytes=verified_bytes,
                         total_bytes=total, current_file=row['path'])
        _, digest = hash_checked_file(session, row['path'], row['source_stat'], hashed)
        if digest != row['sha256']:
            raise ValueError('local source SHA256 changed before cleanup')
    journal['state'] = 'cleaning'
    atomic_json(journal_path, journal)
    for row in rows:
        name = row['path']
        if name not in removable:
            continue
        closed_session(session, output)
        if sha256(manifest_path) != manifest_digest:
            raise ValueError('manifest changed during cleanup')
        for metadata in ('episode.json', 'events.jsonl'):
            if metadata in row_by_path:
                saved = row_by_path[metadata]
                if file_identity(checked_path(session, metadata)) != saved['source_stat']:
                    raise ValueError('recording metadata changed during cleanup')
        if name not in missing_allowed:
            if file_identity(checked_path(session, name)) != row['source_stat']:
                raise ValueError('source changed since cleanup verification')
            entries[name] = {'state': 'pending_unlink', 'source_stat': row['source_stat'],
                             'bytes': row['bytes'], 'intent_at': now()}
            journal['files'] = entries
            atomic_json(journal_path, journal)
            unlink_exact_file(session, name, row['source_stat'])
        entries[name] = {**entries[name], 'state': 'deleted', 'deleted_at': now()}
        journal['files'] = entries
        atomic_json(journal_path, journal)
        if progress:
            progress('cleaning', deleted_bytes=sum(row_by_path[path]['bytes'] for path in entries
                                                  if entries[path]['state'] == 'deleted'),
                     total_bytes=total, current_file=name)
    remaining = {name for _, name in payload_files(session)}
    if remaining != set(row_by_path) - removable:
        raise ValueError('unexpected payload after cleanup')
    journal.update(state='cleaned', cleaned_at=now())
    atomic_json(journal_path, journal)
    result = {'state': 'cleaned', 'status': 'cleaned', 'cleaned_at': journal['cleaned_at'],
              'cpfs_destination': receipt['cpfs_destination'], 'cpfs_receipt_file': '_CPFS_VERIFIED.json',
              'receipt_sha256': receipt_digest, 'manifest_sha256': manifest_digest,
              'deleted_bytes': sum(row_by_path[name]['bytes'] for name in removable),
              'retained_bytes': sum(row['bytes'] for row in rows if row['path'] not in removable),
              'files_deleted': len(removable), 'restorable_from_cpfs': True}
    atomic_json(session / 'cleanup.json', result)
    return result
