#!/usr/bin/env python3
"""Upload one finalized VLN session to MinIO.

Credentials are intentionally environment-only.  The CPFS synchronizer should
pull only sessions whose final ``_SUCCESS`` object exists.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import sys
import time
from pathlib import Path
from typing import Any


EXCLUDED = {"_SUCCESS", "LOCAL_READY", "manifest.json", "upload_status.json", "upload.log"}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def inventory(session: Path) -> list[dict[str, Any]]:
    rows = []
    for path in sorted(session.rglob("*")):
        if not path.is_file() or path.name in EXCLUDED or path.suffix == ".part":
            continue
        rows.append({"path": path.relative_to(session).as_posix(), "bytes": path.stat().st_size, "sha256": sha256(path)})
    return rows


def env_required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing required environment variable: {name}")
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--endpoint", default=os.environ.get("MINIO_ENDPOINT", "PRIVATE_NETWORK_HOST:9000"))
    parser.add_argument("--bucket", default=os.environ.get("MINIO_BUCKET", "vln-test"))
    parser.add_argument("--prefix", default=os.environ.get("MINIO_PREFIX", "vln-recordings"))
    parser.add_argument("--retries", type=int, default=int(os.environ.get("VLN_UPLOAD_RETRIES", "4")))
    parser.add_argument("--secure", action="store_true", default=os.environ.get("MINIO_SECURE", "").lower() in {"1", "true", "yes"})
    args = parser.parse_args()
    session = args.session.resolve()
    try:
        from minio import Minio
    except ImportError as exc:
        raise RuntimeError("install minio on the robot: python3 -m pip install minio") from exc
    access = env_required("MINIO_ACCESS_KEY")
    secret = env_required("MINIO_SECRET_KEY")
    endpoint = args.endpoint.replace("https://", "").replace("http://", "").strip("/")
    client = Minio(endpoint, access_key=access, secret_key=secret, secure=args.secure)
    if not client.bucket_exists(args.bucket):
        raise RuntimeError(f"bucket does not exist or is inaccessible: {args.bucket}")
    episode = json.loads((session / "episode.json").read_text(encoding="utf-8"))
    robot_id = episode.get("robot_id", "unknown_robot")
    date = str(episode.get("started_at", "unknown"))[:10]
    session_id = episode.get("episode_id", session.name)
    remote_root = "/".join(x.strip("/") for x in (args.prefix, "raw", robot_id, date, session_id) if x)
    rows = inventory(session)
    manifest = {
        "schema_version": "vln-realworld-0.1",
        "episode_id": session_id,
        "robot_id": robot_id,
        "created_at": episode.get("ended_at", episode.get("started_at")),
        "files": rows,
        "upload": {"status": "uploading", "remote_root": remote_root},
    }
    (session / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    rows = inventory(session)
    manifest["files"] = rows
    (session / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    objects = [p for p in sorted(session.rglob("*")) if p.is_file() and p.name not in EXCLUDED and p.suffix != ".part"]
    errors: list[str] = []
    for path in objects:
        key = f"{remote_root}/{path.relative_to(session).as_posix()}"
        last = None
        for attempt in range(1, max(1, args.retries) + 1):
            try:
                client.fput_object(args.bucket, key, str(path), content_type=mimetypes.guess_type(str(path))[0] or "application/octet-stream")
                last = None
                break
            except Exception as exc:  # network errors are retried; final error is preserved
                last = exc
                time.sleep(min(2 ** (attempt - 1), 15))
        if last is not None:
            errors.append(f"{path}: {last}")
            break
    if errors:
        manifest["upload"] = {"status": "failed", "errors": errors, "remote_root": remote_root}
        (session / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        (session / "upload_status.json").write_text(json.dumps(manifest["upload"], ensure_ascii=False, indent=2), encoding="utf-8")
        print("upload failed", *errors, sep="\n", file=sys.stderr)
        return 2

    # Publish the final manifest before the marker.  The marker is intentionally
    # last; CPFS only syncs sessions with it.
    manifest["upload"] = {"status": "uploaded", "remote_root": remote_root, "success_marker": f"{remote_root}/_SUCCESS"}
    (session / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    client.fput_object(args.bucket, f"{remote_root}/manifest.json", str(session / "manifest.json"), content_type="application/json")
    success = {"schema_version": "vln-realworld-0.1", "episode_id": session_id, "manifest_sha256": sha256(session / "manifest.json"), "files": len(rows)}
    marker = session / "_SUCCESS"
    marker.write_text(json.dumps(success, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    client.fput_object(args.bucket, f"{remote_root}/_SUCCESS", str(marker), content_type="application/json")
    (session / "upload_status.json").write_text(json.dumps(manifest["upload"], ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"uploaded s3://{args.bucket}/{remote_root}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"upload error: {exc}", file=sys.stderr)
        raise SystemExit(1)
