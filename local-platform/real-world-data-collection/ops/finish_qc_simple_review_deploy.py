#!/usr/bin/env python3
"""Finish the verified Python rollout's static/doc update without process signals.

For the journaled 2026-10-12 deployment only. All Python modules must already
match the tested stage. Preserve the old static tree; do not touch data/queues.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.request
import uuid

STAGE = Path('/opt/vln-workspace/vln-qc-team/simple_review_deploy.6y4twwvu')
OPERATION = STAGE / 'deployment_20261012T115728Z-77319d18'
sys.path.insert(0, str(STAGE))
import deploy_qc_simple_review as deploy


def main():
    manifest_path = OPERATION / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    for name in ('qc_store.py', 'qc_workflow.py', 'qc_team_server.py'):
        expected = deploy.digest(STAGE / name)
        if any(deploy.digest(root / name) != expected for root in (deploy.RELEASE, deploy.RUNTIME)):
            raise RuntimeError('Python rollout is not fully installed: ' + name)
    static = deploy.RELEASE / 'replay_static'
    replacement = OPERATION / 'replay_static'
    if static.is_symlink() or static.resolve() != static:
        raise RuntimeError('expected the original real static directory')
    if replacement.resolve() != replacement or not replacement.is_relative_to(STAGE):
        raise RuntimeError('unexpected replacement directory')
    if deploy.digest(replacement / deploy.STATIC_FILE) != deploy.digest(STAGE / 'replay_static' / deploy.STATIC_FILE):
        raise RuntimeError('replacement JS mismatch')
    # This recovery changes only workbench JS. Abort if another asset changed.
    for original in static.iterdir():
        if original.name == deploy.STATIC_FILE:
            continue
        if not original.is_file() or deploy.digest(original) != deploy.digest(replacement / original.name):
            raise RuntimeError('unrelated static asset differs: ' + original.name)
    token = uuid.uuid4().hex[:10]
    backup = deploy.RELEASE / ('replay_static.backup-recovery-' + token)
    if backup.exists() or backup.parent.resolve() != deploy.RELEASE:
        raise RuntimeError('invalid static backup target')
    # The document and Python paths already point at writable workspace files.
    deploy.replace_file(STAGE / 'QC_QUICKSTART_zh.md', deploy.RUNTIME / 'QC_QUICKSTART_zh.md', token)
    if deploy.digest(deploy.RELEASE / 'QC_QUICKSTART_zh.md') != deploy.digest(STAGE / 'QC_QUICKSTART_zh.md'):
        raise RuntimeError('document deployment mismatch')
    os.rename(static, backup)
    try:
        deploy.replace_link(static, replacement, token)
        # confined() resolves BOTH paths on every request, so an existing server
        # configured with the original real directory follows this whole-tree
        # link safely. No restart (and no scan/converter interruption) is needed.
        with urllib.request.urlopen('http://127.0.0.1:8096/qc_workbench.js', timeout=20) as response:
            body = response.read()
        if hashlib.sha256(body).hexdigest() != deploy.digest(STAGE / 'replay_static' / deploy.STATIC_FILE):
            raise RuntimeError('live JS mismatch')
    except Exception:
        if static.is_symlink() and static.resolve() == replacement:
            static.unlink()
        if not static.exists():
            os.rename(backup, static)
        raise
    with urllib.request.urlopen('http://127.0.0.1:8096/api/qc/workflow', timeout=30) as response:
        board = json.load(response)
    if 'summary' not in board or 'assignments' not in board:
        raise RuntimeError('unexpected workflow response; files remain installed')
    manifest['state'] = 'committed_after_static_recovery'
    manifest['events'].append({'at': deploy.now(), 'event': 'static_recovery_verified',
                               'backup': str(backup), 'summary': board['summary'],
                               'no_process_signals': True})
    deploy.atomic_json(manifest_path, manifest)
    print(json.dumps({'state': manifest['state'], 'summary': board['summary'],
                      'manifest': str(manifest_path), 'static_backup': str(backup)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
