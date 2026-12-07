"""Bounded filesystem smoke test, not a ROS recording or a disk repair.

Only creates/removes one uniquely named test directory below the supplied root.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

p = argparse.ArgumentParser()
p.add_argument('root', type=Path)
p.add_argument('--mib', type=int, default=64, choices=(64, 256, 512))
a = p.parse_args()
assert a.root.is_dir(), 'Output root must already exist'
started = time.monotonic()
block = os.urandom(1024 * 1024)
expected_hash = hashlib.sha256()
for _ in range(a.mib):
    expected_hash.update(block)
expected = expected_hash.hexdigest()
with tempfile.TemporaryDirectory(prefix='.storage-check-', dir=a.root) as tmp:
    directory = Path(tmp)
    path = directory / 'payload.tmp'
    with path.open('xb') as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for _ in range(a.mib):
            f.write(block)
        f.flush()
        os.fsync(f.fileno())
    written = time.monotonic()
    final = path.with_suffix('.verified')
    path.rename(final)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    with final.open('rb') as f:
        if hasattr(os, 'posix_fadvise'):
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        digest = hashlib.sha256()
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
    assert digest.hexdigest() == expected, 'Readback mismatch'
    stats = os.statvfs(a.root)
    print(json.dumps({'ok': True, 'root': str(a.root), 'test_bytes': a.mib * 1024 * 1024,
                      'write_fsync_seconds': written-started,
                      'write_MB_s': a.mib * 1024 * 1024 / 1e6 / (written-started),
                      'readback_sha256': digest.hexdigest(),
                      'free_bytes': stats.f_bavail * stats.f_frsize,
                      'fsync_rename_flock': True}, indent=2))
