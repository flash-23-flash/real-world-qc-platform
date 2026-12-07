#!/usr/bin/env python3
"""Verify and publish one known MinIO session without listing or deleting objects.

Credentials come from MINIO_ACCESS_KEY / MINIO_SECRET_KEY or JSON on stdin.
Incomplete downloads stay outside the replay root. Existing sessions are never
overwritten; an already ready session is reverified for idempotent retries.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import sys
import tempfile
import stat
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath


@contextmanager
def session_lock(path: Path, key: str):
    if sys.platform == 'linux':
        import fcntl
        # Do not unlink a flock file: another waiter may already hold its inode.
        with path.open('a+', encoding='utf-8') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stream.seek(0)
            stream.truncate()
            stream.write(f'pid={os.getpid()} session={key}\n')
            stream.flush()
            yield
    else:
        with path.open('x', encoding='utf-8') as stream:
            stream.write(f'pid={os.getpid()} session={key}\n')
        try:
            yield
        finally:
            path.unlink()


def safe_relative(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise ValueError("invalid relative path")
    if any(ord(c) < 32 for c in value) or any(p in {"", ".", ".."} for p in value.split("/")):
        raise ValueError("unsafe path component")
    path = PurePosixPath(value)
    if path.is_absolute():
        raise ValueError("absolute path rejected")
    return path


def digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def get_small(client, bucket: str, key: str) -> bytes:
    response = client.get_object(bucket, key)
    try:
        content = response.read(8 * 1024 * 1024 + 1)
        if len(content) > 8 * 1024 * 1024:
            raise ValueError("metadata exceeds 8 MiB limit")
        return content
    finally:
        response.close()
        response.release_conn()


def validate_manifest(marker_bytes: bytes, manifest_bytes: bytes) -> tuple[dict, list[dict]]:
    marker = json.loads(marker_bytes)
    manifest = json.loads(manifest_bytes)
    if hashlib.sha256(manifest_bytes).hexdigest() != marker.get("manifest_sha256"):
        raise ValueError("manifest SHA256 differs from _SUCCESS")
    rows = manifest.get("files")
    if not isinstance(rows, list) or not rows or type(marker.get("files")) is not int or marker["files"] != len(rows):
        raise ValueError("invalid manifest file count")
    if marker.get("episode_id") != manifest.get("episode_id"):
        raise ValueError("marker/manifest episode_id mismatch")
    paths = set()
    for row in rows:
        path = safe_relative(row["path"]).as_posix()
        if path.split("/")[0] in {"manifest.json", "_SUCCESS", "CPFS_READY", ".SYNC_IN_PROGRESS"} or path in paths:
            raise ValueError("reserved or duplicate manifest path")
        if type(row.get("bytes")) is not int or row["bytes"] < 0:
            raise ValueError("invalid byte count")
        if not isinstance(row.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"]):
            raise ValueError("invalid SHA256")
        paths.add(path)
    for path in paths:
        if any(parent.as_posix() in paths for parent in PurePosixPath(path).parents):
            raise ValueError("file/directory path conflict")
    if "episode.json" not in paths:
        raise ValueError("manifest must include episode.json")
    if manifest.get("schema_version") == "vln-realworld-screen-0.1" and "derived/head_rgb.mp4" not in paths:
        raise ValueError("screen manifest must include derived/head_rgb.mp4")
    return manifest, rows


def verify_files(directory: Path, rows: list[dict], progress=None) -> None:
    root = directory.resolve()
    verified = 0
    for row in rows:
        path = directory / row["path"]
        path.resolve().relative_to(root)
        for parent in (path, *path.parents):
            if parent == root:
                break
            if parent.is_symlink():
                raise ValueError("symlink in verified payload")
        before = path.stat()
        if not stat.S_ISREG(before.st_mode) or before.st_size != row["bytes"]:
            raise ValueError(f"size/type mismatch: {row['path']}")
        sha = hashlib.sha256()
        with path.open('rb') as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
                raise ValueError("payload identity changed before verification")
            for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
                sha.update(block)
                verified += len(block)
                if progress:
                    progress(verified, row['path'])
            after = os.fstat(stream.fileno())
        final_stat = path.stat()
        # CPFS uses Linux ctime. On Windows CPython's path stat and fstat may
        # expose creation/change time differently; never compare those domains.
        identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) + ((s.st_ctime_ns,) if os.name == 'posix' else ())
        if identity(before) != identity(after) or identity(after) != identity(final_stat) or sha.hexdigest() != row["sha256"]:
            raise ValueError(f"size/SHA256 mismatch: {row['path']}")


def verify_episode(directory: Path, robot_id: str, episode_id: str) -> None:
    episode = json.loads((directory / "episode.json").read_text(encoding="utf-8"))
    if episode.get("episode_id") != episode_id or episode.get("robot_id") != robot_id:
        raise ValueError("episode metadata differs from session key")


def _rename_no_replace(staging: Path, final: Path) -> None:
    if sys.platform == "win32":
        os.rename(staging, final)  # Windows refuses an existing destination.
        return
    if sys.platform != "linux":
        raise RuntimeError("no-replace publication requires Linux or Windows")
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "renameat2 unavailable")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    if renameat2(-100, os.fsencode(staging), -100, os.fsencode(final), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(final))


def publish_no_replace(staging: Path, final: Path) -> None:
    try:
        _rename_no_replace(staging, final)
        return
    except OSError as exc:
        if exc.errno not in {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}:
            raise
    # Some CPFS FUSE mounts reject renameat2 flags. Exclusively claim the
    # destination and keep it invisible to Catalog until every file is moved.
    # Never fall back to a replacing rename of the entire destination directory.
    final.mkdir(exist_ok=False)
    claim = {'manifest_sha256': digest(staging / 'manifest.json'),
             'source': 'sync_cpfs_session', 'created_at': datetime.now(timezone.utc).isoformat()}
    (final / '.SYNC_IN_PROGRESS').write_text(json.dumps(claim), encoding='utf-8')
    for path in staging.iterdir():
        if path.name not in {"_SUCCESS", "CPFS_READY"}:
            path.rename(final / path.name)
    (staging / "CPFS_READY").rename(final / "CPFS_READY")
    (staging / "_SUCCESS").rename(final / "_SUCCESS")  # Replay visibility gate.
    (final / '.SYNC_IN_PROGRESS').unlink()
    staging.rmdir()  # Only the now-empty directory created by this attempt.


def sync_session(client, bucket: str, session_key: str, prefix: str, dest: Path, progress=None) -> Path:
    key = safe_relative(session_key).as_posix()
    prefix = safe_relative(prefix).as_posix()
    if not key.startswith(prefix + "/raw/"):
        raise ValueError("session key must be under prefix/raw/")
    relative = safe_relative(key[len(prefix) + 1:])
    if len(relative.parts) != 4:
        raise ValueError("expected raw/<robot_id>/<date>/<session_id>")
    marker_bytes = get_small(client, bucket, key + "/_SUCCESS")
    manifest_bytes = get_small(client, bucket, key + "/manifest.json")
    manifest, rows = validate_manifest(marker_bytes, manifest_bytes)
    total_bytes = sum(row['bytes'] for row in rows)
    downloaded_bytes = 0
    def report(phase, count=0, path=''):
        if progress:
            progress(phase, count, total_bytes, path)
    if manifest.get("episode_id") != relative.name:
        raise ValueError("session key/manifest episode_id mismatch")
    if manifest.get("robot_id") != relative.parts[1]:
        raise ValueError("session key/manifest robot_id mismatch")
    remote_root = manifest.get("upload", {}).get("remote_root")
    if remote_root is not None and remote_root != key:
        raise ValueError("manifest remote_root differs from session key")
    dest = dest.resolve()
    final = dest.joinpath(*relative.parts)
    final.resolve().relative_to(dest)
    # A sibling staging directory is not discoverable by the replay scanner.
    work = dest.parent / ("." + dest.name + "-syncing")
    work.mkdir(parents=True, exist_ok=True)
    lock = work / (hashlib.sha256(key.encode()).hexdigest() + ".lock")
    guard = session_lock(lock, key)
    guard.__enter__()
    staging = None
    try:
        if final.exists() and not ((final / 'CPFS_READY').is_file() and (final / '_SUCCESS').is_file()):
            progress_marker = final / '.SYNC_IN_PROGRESS'
            if progress_marker.is_file():
                claim = json.loads(progress_marker.read_text(encoding='utf-8'))
                if claim.get('source') == 'sync_cpfs_session' and claim.get('manifest_sha256') == hashlib.sha256(manifest_bytes).hexdigest():
                    retained = work / (relative.name + '-interrupted-publication-' + uuid.uuid4().hex)
                    # Preserve interrupted owned payloads, never remove/overwrite them.
                    final.rename(retained)
                    print(f'Interrupted publication preserved: {retained}', flush=True)
        if final.exists():
            if not (final / "CPFS_READY").is_file():
                raise FileExistsError(f"existing incomplete session left untouched: {final}")
            if (final / "manifest.json").read_bytes() != manifest_bytes or (final / "_SUCCESS").read_bytes() != marker_bytes:
                raise FileExistsError("existing session metadata differs; refusing to overwrite")
            verify_files(final, rows, lambda n, p: report('cpfs_verifying', n, p))
            verify_episode(final, relative.parts[1], relative.name)
            print(f"ALREADY_READY verified {final}", flush=True)
            return final
        staging = Path(tempfile.mkdtemp(prefix=relative.name + "-", dir=work))
        for row in rows:
            target = staging / row["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_name(target.name + ".part")
            response = client.get_object(bucket, key + "/" + row["path"])
            try:
                size = 0
                sha = hashlib.sha256()
                with part.open("xb") as stream:
                    for block in response.stream(1024 * 1024):
                        size += len(block)
                        if size > row["bytes"]:
                            raise ValueError(f"object exceeds declared size: {row['path']}")
                        sha.update(block)
                        stream.write(block)
                        report('cpfs_downloading', downloaded_bytes + size, row['path'])
                    stream.flush()
                    os.fsync(stream.fileno())
                if size != row["bytes"] or sha.hexdigest() != row["sha256"]:
                    raise ValueError(f"download size/SHA256 mismatch: {row['path']}")
                part.replace(target)
            finally:
                response.close()
                response.release_conn()
            print(f"VERIFIED {row['path']} bytes={size} sha256={sha.hexdigest()}", flush=True)
            downloaded_bytes += size
        verify_files(staging, rows, lambda n, p: report('cpfs_verifying', n, p))
        verify_episode(staging, relative.parts[1], relative.name)
        # Reject a concurrently changed source before publishing the local copy.
        if get_small(client, bucket, key + "/_SUCCESS") != marker_bytes:
            raise ValueError("source marker changed during sync")
        (staging / "manifest.json").write_bytes(manifest_bytes)
        (staging / "_SUCCESS").write_bytes(marker_bytes)
        ready = {
            "synced_at": datetime.now(timezone.utc).isoformat(),
            "source": f"s3://{bucket}/{key}",
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "files": len(rows), "bytes": sum(row["bytes"] for row in rows),
            "verified": True,
        }
        (staging / "CPFS_READY").write_text(json.dumps(ready, indent=2) + "\n", encoding="utf-8")
        final.parent.mkdir(parents=True, exist_ok=True)
        final.parent.resolve().relative_to(dest)
        if final.exists():
            raise FileExistsError(f"destination appeared during sync: {final}")
        publish_no_replace(staging, final)
        print(f"CPFS_READY {final}", flush=True)
        return final
    except Exception:
        if staging is not None:
            print(f"Unpublished staging retained for diagnosis: {staging}", file=sys.stderr)
        raise
    finally:
        guard.__exit__(None, None, None)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-key", required=True)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--prefix", default=os.getenv("MINIO_PREFIX", "vln-recordings"))
    parser.add_argument("--endpoint", default=os.getenv("MINIO_ENDPOINT", "PRIVATE_NETWORK_HOST:9000"))
    parser.add_argument("--bucket", default=os.getenv("MINIO_BUCKET", "vln-test"))
    parser.add_argument("--region", default=os.getenv("MINIO_REGION", "us-east-1"))
    parser.add_argument("--credentials-stdin", action="store_true", help="read {access,secret} JSON from stdin instead of environment")
    parser.add_argument("--secure", action="store_true", default=os.getenv("MINIO_SECURE", "").lower() in {"1", "true", "yes"})
    args = parser.parse_args()
    from minio import Minio
    import urllib3
    access, secret = os.getenv("MINIO_ACCESS_KEY"), os.getenv("MINIO_SECRET_KEY")
    if args.credentials_stdin:
        credentials = json.loads(sys.stdin.read().lstrip("\ufeff"))
        access, secret = credentials.get("access"), credentials.get("secret")
    if not access or not secret:
        raise ValueError("set MINIO_ACCESS_KEY and MINIO_SECRET_KEY")
    client = Minio(
        args.endpoint, access_key=access, secret_key=secret,
        secure=args.secure, region=args.region,
        http_client=urllib3.PoolManager(timeout=urllib3.Timeout(connect=10, read=60), retries=2),
    )
    sync_session(client, args.bucket, args.session_key, args.prefix, args.dest)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"sync error: {exc}", file=sys.stderr)
        raise SystemExit(1)
