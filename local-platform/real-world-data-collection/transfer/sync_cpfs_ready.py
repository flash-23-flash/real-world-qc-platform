#!/usr/bin/env python3
"""Pull only completed VLN sessions from MinIO into CPFS.

This replaces the broad ``sync_vln_recordings.py`` behavior for the production
path: a session becomes visible only after its remote ``_SUCCESS`` marker.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing {name}")
    return value


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default=os.environ.get("MINIO_ENDPOINT", "PRIVATE_NETWORK_HOST:9000"))
    parser.add_argument("--bucket", default=os.environ.get("MINIO_BUCKET", "vln-test"))
    parser.add_argument("--prefix", default=os.environ.get("MINIO_PREFIX", "vln-recordings"))
    parser.add_argument("--dest", type=Path, default=Path(os.environ.get("VLN_RECORDINGS_DEST", "/opt/vln-data/open_data/vln-recordings")))
    parser.add_argument("--secure", action="store_true", default=os.environ.get("MINIO_SECURE", "").lower() in {"1", "true", "yes"})
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--derive", action="store_true", help="run derive_session.py after a verified sync")
    args = parser.parse_args()
    try:
        from minio import Minio
    except ImportError as exc:
        raise RuntimeError("install minio: python3 -m pip install minio") from exc
    endpoint = args.endpoint.replace("https://", "").replace("http://", "").strip("/")
    client = Minio(endpoint, access_key=required("MINIO_ACCESS_KEY"), secret_key=required("MINIO_SECRET_KEY"), secure=args.secure)
    prefix = args.prefix.strip("/")
    ready_prefix = prefix + "/raw/" if prefix else "raw/"
    while True:
        markers = [o for o in client.list_objects(args.bucket, prefix=ready_prefix, recursive=True) if o.object_name.endswith("/_SUCCESS")]
        for marker in markers:
            session_key = marker.object_name[: -len("/_SUCCESS")]
            relative_session = session_key[len(prefix) + 1:] if prefix and session_key.startswith(prefix + "/") else session_key
            final_dir = args.dest / relative_session
            if (final_dir / "CPFS_READY").is_file():
                continue
            staging = args.dest / ".syncing" / relative_session
            staging.mkdir(parents=True, exist_ok=True)
            objects = list(client.list_objects(args.bucket, prefix=session_key + "/", recursive=True))
            for obj in objects:
                rel = obj.object_name[len(session_key) + 1:]
                target = staging / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                part = target.with_name(target.name + ".part")
                response = client.get_object(args.bucket, obj.object_name)
                try:
                    with part.open("wb") as fh:
                        for block in response.stream(1024 * 1024):
                            fh.write(block)
                    part.replace(target)
                finally:
                    response.close()
                    response.release_conn()
            manifest_path = staging / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            for row in manifest.get("files", []):
                local = staging / row["path"]
                if not local.is_file() or local.stat().st_size != int(row["bytes"]) or sha256(local) != row["sha256"]:
                    raise RuntimeError(f"hash/size check failed: {local}")
            final_dir.parent.mkdir(parents=True, exist_ok=True)
            if final_dir.exists():
                # A previous interrupted publish is never treated as complete;
                # this is the exact per-session target, not the CPFS root.
                shutil.rmtree(final_dir)
            staging.replace(final_dir)
            (final_dir / "CPFS_READY").write_text(json.dumps({"synced_at": time.time(), "source": marker.object_name}) + "\n", encoding="utf-8")
            if args.derive:
                derive = Path(__file__).with_name("derive_session.py")
                subprocess.run([sys.executable, str(derive), "--session", str(final_dir)], check=False)
            print(f"synced {marker.object_name} -> {final_dir}", flush=True)
        if args.once:
            return 0
        time.sleep(max(1, args.interval))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"sync error: {exc}", file=sys.stderr)
        raise SystemExit(1)
