#!/usr/bin/env python3
"""Publish a verified CPFS staging directory without downloading its payload again.

The default is read-only.  ``--apply`` is required for the two remote writes:
publishing the local staging directory and writing the signed CPFS receipt.
This helper never removes MinIO source objects or unrelated staging copies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

from cpfs_receipt import sign_receipt  # imported to keep the key dependency explicit
from publish_cpfs_receipt import publish_receipt
from sync_cpfs_session import (
    get_small,
    publish_no_replace,
    safe_relative,
    validate_manifest,
    verify_episode,
    verify_files,
)


def _key_parts(key: str, prefix: str):
    key = safe_relative(key).as_posix()
    prefix = safe_relative(prefix).as_posix()
    if not key.startswith(prefix + "/raw/"):
        raise ValueError("session key must be under prefix/raw/")
    relative = safe_relative(key[len(prefix) + 1 :])
    if len(relative.parts) != 4:
        raise ValueError("expected raw/<robot_id>/<date>/<session_id>")
    return key, relative


def recover(client, bucket: str, key: str, prefix: str, staging: Path,
            dest: Path, private_key: Path | None, apply: bool) -> Path:
    key, relative = _key_parts(key, prefix)
    staging = staging.resolve()
    dest = dest.resolve()
    staging.relative_to(dest.parent)
    if not staging.is_dir() or (staging / ".SYNC_IN_PROGRESS").exists():
        raise ValueError("staging must be an owned, complete directory")
    if any(path.name.endswith(".part") for path in staging.rglob("*")):
        raise ValueError("staging contains an unfinished .part file")
    final = dest.joinpath(*relative.parts)
    final.resolve().relative_to(dest)
    if final.exists():
        raise FileExistsError(f"destination already exists: {final}")

    marker = get_small(client, bucket, key + "/_SUCCESS")
    manifest_bytes = get_small(client, bucket, key + "/manifest.json")
    manifest, rows = validate_manifest(marker, manifest_bytes)
    if manifest.get("episode_id") != relative.name or manifest.get("robot_id") != relative.parts[1]:
        raise ValueError("manifest/session identity mismatch")
    if manifest.get("upload", {}).get("remote_root") not in (None, key):
        raise ValueError("manifest remote_root differs from session key")
    verify_files(staging, rows)
    verify_episode(staging, relative.parts[1], relative.name)
    if get_small(client, bucket, key + "/_SUCCESS") != marker:
        raise ValueError("source marker changed during verification")
    print(f"VERIFIED staging={staging} files={len(rows)} bytes={sum(r['bytes'] for r in rows)}")
    if not apply:
        print("DRY RUN: no CPFS or MinIO writes performed")
        return final
    if private_key is None:
        raise ValueError("--private-key is required with --apply")
    (staging / "manifest.json").write_bytes(manifest_bytes)
    (staging / "_SUCCESS").write_bytes(marker)
    ready = {
        "synced_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "source": f"s3://{bucket}/{key}",
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "files": len(rows), "bytes": sum(r["bytes"] for r in rows), "verified": True,
        "recovered_from_staging": True,
    }
    (staging / "CPFS_READY").write_text(json.dumps(ready, indent=2) + "\n", encoding="utf-8")
    final.parent.mkdir(parents=True, exist_ok=True)
    publish_no_replace(staging, final)
    publish_receipt(client, bucket, key, prefix, dest, private_key)
    print(f"CPFS_READY and CPFS receipt published: {final}")
    return final


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-key", required=True)
    parser.add_argument("--staging", type=Path, required=True)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--prefix", default=os.getenv("MINIO_PREFIX", "vln-recordings"))
    parser.add_argument("--bucket", default=os.getenv("MINIO_BUCKET", "vln-test"))
    parser.add_argument("--private-key", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    from pipeline_common import minio_client
    recover(minio_client(), args.bucket, args.session_key, args.prefix,
            args.staging, args.dest, args.private_key, args.apply)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"recovery error: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
