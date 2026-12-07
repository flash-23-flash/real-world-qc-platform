#!/usr/bin/env python3
"""Read-only source recovery uploader for robot 381.

The source external NTFS volume is deliberately mounted read-only.  This
batch writes only state/progress on the system disk and publishes immutable
objects to the original MinIO key; it never writes or removes source files.
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path

ROOT = Path("/mnt/vln-external/vln-recordings/381")
STATE = Path("/home/robot/flash/auto_pipeline/logs/recovery_381")
LOG = STATE / "recovery.log"
CODE = Path("/home/robot/flash/auto_pipeline")
STATE.mkdir(parents=True, exist_ok=True)

cfg = json.loads((CODE / "credentials.json").read_text())
for name in (
    "MINIO_ENDPOINT", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY", "MINIO_REGION",
    "MINIO_SECURE", "MINIO_BUCKET", "MINIO_PREFIX",
):
    if cfg.get(name) is not None:
        os.environ[name] = str(cfg[name])

sys.path.insert(0, str(CODE))
from pipeline_common import minio_client  # noqa: E402
from recover_external_upload import _remote_success, upload_session  # noqa: E402
from robot_archive_safety import payload_files  # noqa: E402

BUCKET = os.environ.get("MINIO_BUCKET", "vln-test")
PREFIX = os.environ.get("MINIO_PREFIX", "vln-recordings")
CLIENT = minio_client()
_last = {"stage": None, "file": None, "bucket": -1}


def log(event: str, **fields) -> None:
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **fields}
    line = json.dumps(record, ensure_ascii=False)
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
        stream.flush()


def key_for(session: Path) -> str:
    return f"{PREFIX}/raw/381/{session.parent.name}/{session.name}"


def already_remote(key: str) -> bool:
    # Any immutable marker is authoritative; do not compare/overwrite old
    # raw-first contract markers with the recovery contract.
    return _remote_success(CLIENT, BUCKET, key) is not None


def progress(stage: str, **fields) -> None:
    current_file = str(fields.get("current_file", ""))
    hashed = int(fields.get("hashed_bytes") or 0)
    bucket = hashed // (512 * 1024 * 1024)
    marker = (stage, current_file, bucket)
    if marker != (_last["stage"], _last["file"], _last["bucket"]):
        _last.update(stage=stage, file=current_file, bucket=bucket)
        log("progress", stage=stage, file=current_file, bytes=hashed)


queue = []
for date_dir in sorted(ROOT.iterdir()):
    if not date_dir.is_dir():
        continue
    for session in sorted(date_dir.iterdir()):
        if not session.is_dir() or not (session / "episode.json").is_file() or not (session / "LOCAL_READY").is_file():
            continue
        if (session / "_SUCCESS").is_file():
            log("skip_local_success", session=session.name, date=date_dir.name)
            continue
        try:
            episode = json.loads((session / "episode.json").read_text())
            status = episode.get("recording_status") or episode.get("status")
            if not episode.get("ended_at") or status not in {"completed", "failed", "stopped", "error"}:
                log("skip_not_ended", session=session.name, status=status)
                continue
            total = sum(path.stat().st_size for path, _ in payload_files(session))
            queue.append((total, date_dir.name, session))
        except Exception as exc:
            log("scan_error", session=session.name, error=repr(exc))
queue.sort(key=lambda item: item[0])
log("queue", count=len(queue), total_bytes=sum(item[0] for item in queue), source=str(ROOT), state=str(STATE))

for total, date, session in queue:
    key = key_for(session)
    try:
        if already_remote(key):
            log("already_remote", session=session.name, date=date, key=key, bytes=total)
            continue
    except Exception as exc:
        log("remote_check_error", session=session.name, date=date, key=key, error=repr(exc))
        continue
    started = time.monotonic()
    log("start", session=session.name, date=date, key=key, bytes=total,
        return_status=(session / "return_status.json").is_file(), manifest=(session / "manifest.json").is_file())
    try:
        result = upload_session(session, STATE, client=CLIENT, bucket=BUCKET,
                                prefix=PREFIX, progress_callback=progress)
        elapsed = time.monotonic() - started
        log("complete", session=session.name, date=date, key=result, bytes=total,
            elapsed_s=round(elapsed, 2), rate_mib_s=round(total / max(1e-9, elapsed) / 1024 / 1024, 2))
    except Exception as exc:
        elapsed = time.monotonic() - started
        log("error", session=session.name, date=date, key=key, bytes=total,
            elapsed_s=round(elapsed, 2), error=repr(exc), traceback=traceback.format_exc())
log("done")
