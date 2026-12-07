#!/usr/bin/env python3
"""Safely archive one externally mounted recording into MinIO/CPFS.

This is deliberately independent from the raw-first return worker.  It never
creates metadata in the recording directory and never removes source bytes.
Only the final ``_SUCCESS`` object means that the complete recovery inventory
was uploaded; a recording's own failed status is retained in that inventory.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import mimetypes
import os
from pathlib import Path
import sys
import time
from contextlib import contextmanager

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from pipeline_common import atomic_json, minio_client, now, read_json
from robot_archive_safety import checked_path, file_identity, payload_files, real_session
from robot_return_worker import ByteProgress, _remote_matches
from sync_cpfs_session import safe_relative

CONTRACT = "vln-archive-recovery-1"
SCHEMA = "vln-recovery-archive-1"
MCAP_MAGIC = b"\x89MCAP0\r\n"


def _hash_stable(path: Path, progress=None) -> tuple[dict, str]:
    """Hash through one fd and reject a changed inode/stat around the read."""
    before = file_identity(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    digest = hashlib.sha256()
    hashed = 0
    try:
        if _identity_fd(fd) != before:
            raise ValueError("source changed while opening")
        while True:
            block = os.read(fd, 2 * 1024 * 1024)
            if not block:
                break
            digest.update(block)
            hashed += len(block)
            if progress:
                progress(hashed)
        if _identity_fd(fd) != before or file_identity(path) != before:
            raise ValueError("source changed while hashing")
    finally:
        os.close(fd)
    return before, digest.hexdigest()


def _change_error(label, expected_stat, actual_stat, expected_sha, actual_sha, path=None):
    where = f" path={path}" if path else ""
    return ValueError(f"{label}{where}; expected_sha256={expected_sha} actual_sha256={actual_sha} "
                      f"expected_stat={expected_stat} actual_stat={actual_stat}")


def _content_guard(identity: dict, digest: str) -> dict:
    """Cross-mount guard; exFAT/FUSE dev+ino may legitimately change."""
    return {"size": identity["size"], "mtime_ns": identity["mtime_ns"], "sha256": digest}


def _identity_fd(fd: int) -> dict:
    value = os.fstat(fd)
    return {"dev": value.st_dev, "ino": value.st_ino,
            "mtime_ns": value.st_mtime_ns, "size": value.st_size}


def _episode(session: Path) -> dict:
    if (session / "episode.json").is_symlink():
        raise ValueError("episode.json may not be a symlink")
    episode = read_json(session / "episode.json", {})
    if not isinstance(episode, dict):
        raise ValueError("episode.json is not an object")
    sid = str(episode.get("episode_id") or episode.get("run_id") or session.name)
    robot = str(episode.get("robot_id") or session.parent.parent.name)
    status = str(episode.get("recording_status") or episode.get("status") or "unknown")
    if sid != session.name or robot != session.parent.parent.name:
        raise ValueError("episode/session identity mismatch")
    if not episode.get("ended_at"):
        raise ValueError("recording has not ended")
    if status not in {"completed", "failed", "stopped", "error"}:
        raise ValueError("unsupported recording status")
    episode.setdefault("episode_id", sid)
    episode.setdefault("robot_id", robot)
    episode["recording_status"] = status
    return episode


def _source_manifest_diff(original, rows):
    if not isinstance(original, dict) or not isinstance(original.get("files"), list):
        return []
    current = {row["path"]: row for row in rows}
    result = []
    for row in original["files"]:
        if not isinstance(row, dict) or not row.get("path"):
            continue
        path, old = row["path"], row.get("sha256")
        current_row = current.get(path)
        if current_row is None or current_row.get("sha256") != old or row.get("source_stat") != current_row.get("source_stat"):
            result.append({"path": path, "original_sha256": old,
                           "current_sha256": current_row.get("sha256") if current_row else None,
                           "original_source_stat": row.get("source_stat"),
                           "current_source_stat": current_row.get("source_stat") if current_row else None})
    for path in sorted(set(current) - {r.get("path") for r in original["files"] if isinstance(r, dict)}):
        result.append({"path": path, "original_sha256": None, "current_sha256": current[path]["sha256"],
                       "original_source_stat": None, "current_source_stat": current[path].get("source_stat")})
    return result


def _bag_report(session: Path, rows):
    bags = []
    for row in rows:
        if not row["path"].lower().endswith(".mcap"):
            continue
        path = checked_path(session, row["path"])
        head_ok = footer_ok = False
        try:
            with path.open("rb") as stream:
                head_ok = stream.read(8) == MCAP_MAGIC
                if path.stat().st_size >= 8:
                    stream.seek(-8, os.SEEK_END)
                    footer_ok = stream.read(8) == MCAP_MAGIC
        except OSError:
            pass
        bags.append({"path": row["path"], "head_ok": head_ok,
                     "footer_ok": footer_ok, "damaged": not (head_ok and footer_ok)})
    return {"bags": bags, "damaged": any(item["damaged"] for item in bags)}


def _evidence_snapshot(session: Path, state: Path, episode: dict, rows, report: dict):
    evidence = state / "recovery_evidence" / str(episode["episode_id"])
    evidence.mkdir(parents=True, exist_ok=True)
    original = read_json(session / "manifest.json")
    ready_path = session / "LOCAL_READY"
    if ready_path.is_symlink() or not ready_path.is_file():
        raise ValueError("LOCAL_READY may not be a symlink")
    snapshots = {}
    for name in ("manifest.json", "LOCAL_READY", "return_status.json", "RETURN_STATUS.json", "return_status"):
        path = session / name
        if path.is_symlink():
            raise ValueError("symlinked source evidence")
        if path.is_file():
            identity, digest = _hash_stable(path)
            body = path.read_bytes()
            if file_identity(path) != identity or hashlib.sha256(body).hexdigest() != digest:
                raise ValueError("source evidence changed while reading")
            (evidence / name).write_bytes(body)
            snapshots[name] = {"source_stat": identity, "source_guard": _content_guard(identity, digest), "sha256": digest}
    atomic_json(evidence / "source_snapshot.json", snapshots)
    atomic_json(evidence / "archive_report.json", report)
    return evidence, snapshots


def _missing(exc):
    code = getattr(exc, "code", "")
    return code in {"NoSuchKey", "NoSuchObject", "NoSuchBucket"} or isinstance(exc, (KeyError, FileNotFoundError))


def _get_json(client, bucket, key):
    try:
        response = client.get_object(bucket, key)
    except Exception as exc:
        if _missing(exc):
            return None
        raise
    try:
        data = response.read()
    finally:
        close = getattr(response, "close", None)
        if close:
            close()
    return json.loads(data.decode("utf-8"))


def _remote_success(client, bucket, key):
    return _get_json(client, bucket, key + "/_SUCCESS")


def _same_inventory(left, right):
    """Compare finalized archive identity while ignoring creation timestamps."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    fields = ("schema_version", "contract", "episode_id", "robot_id",
              "recording_status", "recording_success")
    if any(left.get(field) != right.get(field) for field in fields):
        return False
    if not isinstance(left.get("upload"), dict) or not isinstance(right.get("upload"), dict):
        return False
    if left["upload"].get("remote_root") != right["upload"].get("remote_root"):
        return False
    def inventory(rows):
        return [{key: row.get(key) for key in ("path", "bytes", "sha256")} for row in rows]
    if not isinstance(left.get("files"), list) or not isinstance(right.get("files"), list):
        return False
    return inventory(left["files"]) == inventory(right["files"])


def _session_key(session: Path, prefix: str) -> str:
    # Exact robot/date/session shape is required; no user supplied path escapes.
    real_session(session, session.parent.parent.parent)
    parts = session.resolve().parts
    if len(parts) < 3:
        raise ValueError("session path is too short")
    robot, date, sid = parts[-3:]
    if any(not item or item in {".", ".."} or "/" in item or "\\" in item for item in (robot, date, sid)):
        raise ValueError("unsafe session identity")
    return safe_relative("/".join(x.strip("/") for x in (prefix, "raw", robot, date, sid) if x)).as_posix()


@contextmanager
def _lease(session: Path, state: Path):
    """Use recorder SessionLease when its lock exists; never create source files."""
    lock = session / ".session.lock"
    if lock.is_symlink():
        raise RuntimeError("session lock may not be a symlink")
    lease = None
    if lock.exists() and os.name == "posix":
        scripts = HERE / "recorder_integrated" / "scripts"
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        try:
            from recorder_runtime import SessionLease
            lease = SessionLease(session)
            # SessionLease.acquire opens a+b, potentially creating a source
            # file during a race. Attach an existing read-only lock instead.
            import fcntl
            lease.stream = lock.open("rb")
            fcntl.flock(lease.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception as exc:
            if lease and lease.stream:
                lease.stream.close()
            raise RuntimeError("recording is active or locked") from exc
    else:
        # A state-disk SessionLease preserves the no-source-write guarantee for
        # older runs and also supports the Windows msvcrt locking path.
        scripts = HERE / "recorder_integrated" / "scripts"
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        from recorder_runtime import SessionLease
        lease = SessionLease(state)
        lease.acquire()
    try:
        yield
    finally:
        lease.release()


def upload_session(session: Path, state_dir: Path, client=None, bucket=None,
                   prefix=None, progress_callback=None) -> str:
    """Upload one ended external session and return its immutable remote key."""
    session = Path(os.path.abspath(session))
    real_session(session, session.parent.parent.parent)
    state_dir = Path(state_dir).resolve()
    if state_dir.is_relative_to(session):
        raise ValueError("state-dir must be outside the recording tree on the system disk")
    state_dir.mkdir(parents=True, exist_ok=True)
    bucket = bucket or os.environ.get("MINIO_BUCKET", "vln-test")
    prefix = prefix if prefix is not None else os.environ.get("MINIO_PREFIX", "vln-recordings")
    episode = _episode(session)
    key = _session_key(session, prefix)
    progress_path = state_dir / (session.name + ".progress.json")
    report_path = state_dir / (session.name + ".recovery_report.json")
    started = now()
    with _lease(session, state_dir):
        episode = _episode(session)
        paths = sorted(payload_files(session), key=lambda item: item[1])
        rows = []
        for path, relative in paths:
            def hash_progress(count, relative=relative):
                if progress_callback:
                    progress_callback("hashing", current_file=relative, hashed_bytes=count)
            identity, digest = _hash_stable(path, hash_progress)
            rows.append({"path": relative, "bytes": identity["size"],
                         "sha256": digest, "source_stat": identity,
                         "source_guard": _content_guard(identity, digest)})
        if (session / "manifest.json").is_symlink():
            raise ValueError("manifest.json may not be a symlink")
        original = read_json(session / "manifest.json")
        bag = _bag_report(session, rows)
        frozen_diff = _source_manifest_diff(original, rows)
        digest_diff = [item for item in frozen_diff if item.get("original_sha256") != item.get("current_sha256")]
        stat_diff = [item for item in frozen_diff if item.get("original_sha256") == item.get("current_sha256") and item.get("original_source_stat") != item.get("current_source_stat")]
        report = {"schema_version": SCHEMA, "contract": CONTRACT,
                  "session_id": episode["episode_id"], "recording_status": episode["recording_status"],
                  "recording_success": episode["recording_status"] == "completed" and bool(bag["bags"]) and not bag["damaged"],
                  "bag": bag, "source_frozen_digest_mismatch": digest_diff,
                  "source_frozen_stat_diff": stat_diff,
                  "started_at": episode.get("started_at"), "ended_at": episode["ended_at"]}
        evidence, snapshots = _evidence_snapshot(session, state_dir, episode, rows, report)
        source_rows = list(rows)
        local_paths = {row["path"]: checked_path(session, row["path"]) for row in rows}
        for file in sorted(evidence.iterdir()):
            relative = "recovery_evidence/" + file.name
            identity, digest = _hash_stable(file)
            rows.append({"path": relative, "bytes": identity["size"], "sha256": digest,
                         "source_guard": _content_guard(identity, digest)})
            local_paths[relative] = file
        report_file = state_dir / (session.name + ".archive_report.json")
        atomic_json(report_file, report)
        identity, digest = _hash_stable(report_file)
        rows.append({"path": "archive_report.json", "bytes": identity["size"], "sha256": digest,
                     "source_guard": _content_guard(identity, digest)})
        local_paths["archive_report.json"] = report_file
        manifest = {"schema_version": SCHEMA, "contract": CONTRACT,
                    "episode_id": episode["episode_id"], "robot_id": episode["robot_id"],
                    "recording_status": episode["recording_status"], "created_at": episode["ended_at"],
                    "files": rows, "upload": {"remote_root": key},
                    "recording_success": report["recording_success"],
                    "allow_partial_index": not report["recording_success"]}
        if client is None:
            client = minio_client()
        existing = _remote_success(client, bucket, key)
        if existing is not None:
            remote_manifest = _get_json(client, bucket, key + "/manifest.json")
            remote_body = (json.dumps(remote_manifest, sort_keys=True, ensure_ascii=False) + "\n").encode() if remote_manifest is not None else b""
            marker_ok = False
            if isinstance(existing, dict) and isinstance(remote_manifest, dict):
                marker_ok = (existing.get("manifest_sha256") == hashlib.sha256(remote_body).hexdigest()
                             and isinstance(remote_manifest.get("files"), list)
                             and existing.get("files") == len(remote_manifest["files"])
                             and existing.get("schema_version") == SCHEMA
                             and existing.get("contract") == CONTRACT
                             and existing.get("episode_id") == manifest["episode_id"]
                             and existing.get("recording_status") == manifest["recording_status"]
                             and existing.get("recording_success") == manifest["recording_success"])
            if not marker_ok or not _same_inventory(remote_manifest, manifest):
                raise ValueError("remote _SUCCESS protects a different archive")
            atomic_json(report_path, report)
            total = sum(row["bytes"] for row in rows)
            digest = hashlib.sha256(json.dumps(remote_manifest, sort_keys=True, ensure_ascii=False).encode() + b"\n").hexdigest()
            atomic_json(progress_path, {"uploaded_bytes": total, "total_bytes": total,
                                        "current_file": "", "bytes_per_sec": 0, "bytes/sec": 0,
                                        "started_at": started, "ended_at": now(),
                                        "sha256": digest, "sha": digest})
            return key
        total = sum(row["bytes"] for row in rows)
        uploaded = 0
        start_clock = time.monotonic()
        for index, row in enumerate(rows):
            path = local_paths[row["path"]]
            identity, digest = _hash_stable(path)
            guard = _content_guard(identity, digest)
            if ("source_guard" in row and guard != row["source_guard"]) or digest != row["sha256"]:
                raise _change_error("source changed before upload", row.get("source_stat"), identity,
                                    row["sha256"], digest, row["path"])
            object_key = key + "/" + row["path"]
            atomic_json(progress_path, {"uploaded_bytes": uploaded, "total_bytes": total,
                                        "current_file": row["path"], "bytes_per_sec": uploaded / max(1e-9, time.monotonic() - start_clock),
                                        "bytes/sec": uploaded / max(1e-9, time.monotonic() - start_clock),
                                        "started_at": started, "sha256": row["sha256"], "sha": row["sha256"]})
            if not _remote_matches(client, bucket, object_key, row):
                counter = ByteProgress(uploaded, total, index, len(rows), row["path"], progress_callback)
                client.fput_object(bucket, object_key, str(path),
                                   content_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                                   part_size=16 * 1024 * 1024, num_parallel_uploads=1,
                                   metadata={"vln-sha256": row["sha256"]}, progress=counter)
                if not _remote_matches(client, bucket, object_key, row):
                    raise ValueError("uploaded object length/checksum metadata mismatch")
            after, digest_after = _hash_stable(path)
            after_guard = _content_guard(after, digest_after)
            if after_guard != row.get("source_guard", _content_guard(identity, row["sha256"])):
                raise _change_error("source changed during upload", identity, after,
                                    row["sha256"], digest_after, row["path"])
            uploaded += row["bytes"]
            rate = uploaded / max(1e-9, time.monotonic() - start_clock)
            atomic_json(progress_path, {"uploaded_bytes": uploaded, "total_bytes": total,
                                        "current_file": row["path"], "bytes_per_sec": rate,
                                        "bytes/sec": rate, "started_at": started,
                                        "sha256": row["sha256"], "sha": row["sha256"]})
        if {relative for _, relative in payload_files(session)} != {row["path"] for row in source_rows}:
            raise ValueError("source inventory changed during upload")
        for row in source_rows:
            current_identity, current_digest = _hash_stable(checked_path(session, row["path"]))
            if _content_guard(current_identity, current_digest) != row.get("source_guard"):
                raise _change_error("source changed before publication", row.get("source_stat"), current_identity,
                                    row["sha256"], current_digest, row["path"])
        for name, snapshot in snapshots.items():
            identity, digest = _hash_stable(session / name)
            if _content_guard(identity, digest) != snapshot.get("source_guard"):
                raise _change_error("source evidence changed before publication", snapshot.get("source_stat"), identity,
                                    snapshot["sha256"], digest, name)
        if _episode(session) != episode:
            raise ValueError("recording boundary changed before publication")
        if _remote_success(client, bucket, key) is not None:
            raise ValueError("remote _SUCCESS appeared during upload")
        body = json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode() + b"\n"
        client.put_object(bucket, key + "/manifest.json", io.BytesIO(body), len(body), content_type="application/json")
        marker = {"schema_version": SCHEMA, "contract": CONTRACT, "episode_id": episode["episode_id"],
                  "manifest_sha256": hashlib.sha256(body).hexdigest(), "files": len(rows),
                  "recording_status": episode["recording_status"], "recording_success": report["recording_success"]}
        marker_body = (json.dumps(marker, sort_keys=True) + "\n").encode()
        client.put_object(bucket, key + "/_SUCCESS", io.BytesIO(marker_body), len(marker_body), content_type="application/json")
        report["ended_at"] = now()
        atomic_json(report_path, report)
        rate = total / max(1e-9, time.monotonic() - start_clock)
        digest = hashlib.sha256(body).hexdigest()
        atomic_json(progress_path, {"uploaded_bytes": total, "total_bytes": total,
                                    "current_file": "", "bytes_per_sec": rate, "bytes/sec": rate,
                                    "started_at": started, "ended_at": report["ended_at"],
                                    "sha256": digest, "sha": digest})
    return key


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--bucket", default=os.environ.get("MINIO_BUCKET", "vln-test"))
    parser.add_argument("--prefix", default=os.environ.get("MINIO_PREFIX", "vln-recordings"))
    args = parser.parse_args(argv)
    print(upload_session(args.session, args.state_dir, bucket=args.bucket, prefix=args.prefix))


# Small compatibility aliases for callers that use the existing worker's API.
upload = upload_session
recover = upload_session
recover_external_upload = upload_session


if __name__ == "__main__":
    main()
