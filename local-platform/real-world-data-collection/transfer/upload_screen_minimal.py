#!/usr/bin/env python3
"""Upload the smallest useful screen-only VLN session.

This uploader is intentionally compatible with restricted MinIO credentials:
it never calls bucket_exists/list_objects/remove_object.  The caller must know
the bucket already exists.  Only the finalized MP4, episode metadata, manifest
and final _SUCCESS marker are written.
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


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing required environment variable: {name}")
    return value


def put(client: Any, bucket: str, key: str, path: Path, retries: int) -> None:
    last: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            client.fput_object(
                bucket,
                key,
                str(path),
                content_type=mimetypes.guess_type(str(path))[0] or "application/octet-stream",
            )
            print(f"PUT {key} ({path.stat().st_size} bytes)", flush=True)
            return
        except Exception as exc:
            last = exc
            if attempt < max(1, retries):
                time.sleep(min(2 ** (attempt - 1), 8))
    assert last is not None
    raise last


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--endpoint", default=os.environ.get("MINIO_ENDPOINT", "PRIVATE_NETWORK_HOST:9000"))
    parser.add_argument("--bucket", default=os.environ.get("MINIO_BUCKET", "vln-test"))
    parser.add_argument("--prefix", default=os.environ.get("MINIO_PREFIX", "vln-recordings"))
    parser.add_argument("--retries", type=int, default=int(os.environ.get("VLN_UPLOAD_RETRIES", "3")))
    parser.add_argument("--secure", action="store_true", default=os.environ.get("MINIO_SECURE", "").lower() in {"1", "true", "yes"})
    args = parser.parse_args()

    try:
        from minio import Minio
    except ImportError as exc:
        raise RuntimeError("minio package is required") from exc

    session = args.session.resolve()
    episode_path = session / "episode.json"
    video_path = session / "derived" / "head_rgb.mp4"
    for path in (episode_path, video_path):
        if not path.is_file():
            raise RuntimeError(f"required file missing: {path}")

    episode = json.loads(episode_path.read_text(encoding="utf-8"))
    episode_id = str(episode.get("episode_id") or session.name)
    robot_id = str(episode.get("robot_id") or "unknown_robot")
    date = str(episode.get("started_at") or "unknown")[:10]
    remote_root = "/".join(x.strip("/") for x in (args.prefix, "raw", robot_id, date, episode_id) if x)

    # Keep the package to the two objects needed by the read-only replay page.
    # In particular, do not include frames.jsonl/qc.json/MCAP in the smoke
    # package: restricted deployment keys may only allow the image artifact and
    # metadata JSON, and the manifest must describe exactly what is uploaded.
    files = [episode_path, video_path]
    rows = [
        {"path": p.relative_to(session).as_posix(), "bytes": p.stat().st_size, "sha256": sha256(p)}
        for p in files
    ]
    manifest = {
        "schema_version": "vln-realworld-screen-0.1",
        "episode_id": episode_id,
        "robot_id": robot_id,
        "created_at": episode.get("ended_at") or episode.get("started_at"),
        "files": rows,
        "upload": {"status": "uploaded", "remote_root": remote_root},
    }

    # Write the manifest locally before uploading it.  Do not include a local
    # _SUCCESS from a previous attempt in the source file set.
    manifest_path = session / "screen_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    marker_path = session / "screen_SUCCESS"
    marker_path.write_text("", encoding="utf-8")

    endpoint = args.endpoint.replace("https://", "").replace("http://", "").strip("/")
    client = Minio(endpoint, access_key=required("MINIO_ACCESS_KEY"), secret_key=required("MINIO_SECRET_KEY"), secure=args.secure)

    # No bucket_exists/list/delete calls: this is the key restriction of the
    # deployment account.  Publish _SUCCESS only after every data object and
    # manifest upload has returned successfully.
    for path in files:
        put(client, args.bucket, f"{remote_root}/{path.relative_to(session).as_posix()}", path, args.retries)
    put(client, args.bucket, f"{remote_root}/manifest.json", manifest_path, args.retries)
    marker = {
        "schema_version": manifest["schema_version"],
        "episode_id": episode_id,
        "manifest_sha256": sha256(manifest_path),
        "files": len(rows),
    }
    marker_path.write_text(json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    put(client, args.bucket, f"{remote_root}/_SUCCESS", marker_path, args.retries)
    print(f"SUCCESS s3://{args.bucket}/{remote_root}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"minimal upload failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
