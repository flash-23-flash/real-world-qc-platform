"""Small shared helpers; never serialize credentials into dataset metadata."""
from __future__ import annotations

import hashlib
import json
import os
import errno
import uuid
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f'.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        # A few robot external disks are exposed through FUSE/NTFS.  Their
        # rename implementation can incorrectly return EEXIST when replacing
        # an existing status file, even though POSIX ``os.replace`` should
        # overwrite it.  Retry with a narrow unlink fallback for this metadata
        # file only; never apply this path to recording payloads.
        try:
            os.replace(temporary, path)
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                raise
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            os.replace(temporary, path)
        if os.name == 'posix':
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        if temporary.exists():
            temporary.unlink()  # Only this call's uniquely created temporary file.


def sha256(path: Path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(data)
    return result.hexdigest()


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def minio_client():
    from minio import Minio
    # Avoid an implicit GetBucketLocation: robot keys need only object access.
    return Minio(os.environ.get('MINIO_ENDPOINT', 'PRIVATE_NETWORK_HOST:9000'),
                 access_key=os.environ['MINIO_ACCESS_KEY'],
                 secret_key=os.environ['MINIO_SECRET_KEY'],
                 secure=os.environ.get('MINIO_SECURE', '0').lower() in ('1', 'true'),
                 region=os.environ.get('MINIO_REGION', 'us-east-1'))


def exclusive_lock(path: Path):
    """Linux kernel releases flock on exit/crash; no stale PID-file lock."""
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open('a+')
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        stream.close()
        raise
    return stream


def error_code(exc):
    # SDK errors may carry request details. Only a short code is public.
    return str(getattr(exc, 'code', type(exc).__name__))[:100]
