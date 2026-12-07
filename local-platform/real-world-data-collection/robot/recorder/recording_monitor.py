#!/usr/bin/env python3
"""Read-only recorder/return monitor.

This process deliberately does not import ROS, invoke ros2, open MCAP files, or
call any recorder control endpoint.  It polls the existing recorder's GET APIs
and writes small JSONL snapshots outside the recording tree.  It is safe to
leave running while a bag is being written.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


BYTES_PER_GB = 1_000_000_000
BYTES_PER_MIB = 1024 * 1024


def _get_json(url: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload if isinstance(payload, dict) else {"data": payload}


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _integer(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _first(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _topic_counts(status: dict[str, Any]) -> dict[str, int]:
    topics = status.get("topics") or status.get("topic_status") or []
    result = {"configured": 0, "selected": 0, "ok": 0, "missing": 0, "timeout": 0, "error": 0}
    if not isinstance(topics, list):
        return result
    result["configured"] = len(topics)
    for topic in topics:
        if not isinstance(topic, dict):
            continue
        if bool(topic.get("selected", topic.get("enabled", False))):
            result["selected"] += 1
        state = str(topic.get("status", topic.get("state", ""))).lower()
        if state in {"ok", "received", "available", "ready", "active"}:
            result["ok"] += 1
        elif "timeout" in state:
            result["timeout"] += 1
        elif state in {"missing", "not_found", "unavailable"}:
            result["missing"] += 1
        elif state in {"error", "failed"}:
            result["error"] += 1
    return result


def _session_list(history: dict[str, Any]) -> list[dict[str, Any]]:
    sessions = history.get("sessions", history.get("records", []))
    return [item for item in sessions if isinstance(item, dict)] if isinstance(sessions, list) else []


def _session_id(session: dict[str, Any]) -> str:
    return str(_first(session, "run_id", "session_id", "id", default=""))


def _return_metrics(session: dict[str, Any]) -> dict[str, Any]:
    receipt = session.get("return_status") or session.get("return") or {}
    if not isinstance(receipt, dict):
        receipt = {}
    cpfs = receipt.get("cpfs_progress") or {}
    if not isinstance(cpfs, dict):
        cpfs = {}
    total = _integer(_first(receipt, "total_bytes", "bytes", default=0))
    uploaded = _integer(_first(receipt, "uploaded_bytes", "sent_bytes", default=0))
    downloaded = _integer(_first(cpfs, "downloaded_bytes", "verified_bytes", default=0))
    if not total:
        total = _integer(_first(session, "local_bytes", "raw_bytes", "recorded_bytes", default=0))
    return {
        "state": _first(receipt, "state", "status", default="unknown"),
        "total_bytes": total,
        "uploaded_bytes": uploaded,
        "cpfs_downloaded_bytes": downloaded,
        "cpfs_progress": _first(receipt, "cpfs_progress", default={}),
        "current_file": _first(receipt, "current_file", default=""),
        "destination": _first(receipt, "cpfs_destination", "destination", default=""),
        "error": _first(receipt, "error", "error_code", default=""),
        "cleaned": bool(session.get("cleaned", False)),
    }


def _snapshot(
    status: dict[str, Any],
    history: dict[str, Any],
    root: Path,
    previous: dict[str, Any] | None,
    now: float,
) -> dict[str, Any]:
    recording = status.get("recording") or {}
    disk = status.get("disk") or {}
    if not isinstance(recording, dict):
        recording = {}
    if not isinstance(disk, dict):
        disk = {}

    active = bool(recording.get("active", status.get("phase") == "recording"))
    run_id = str(_first(recording, "run_id", "session_id", default=status.get("run_id", "")))
    bytes_now = _integer(_first(recording, "bytes", "raw_bytes", "recorded_bytes", default=0))
    duration = _number(_first(recording, "duration_s", "duration", default=0))
    reported_rate = _number(_first(recording, "rate_bytes_s", "write_rate_bytes_s", default=0))
    prev_recording = (previous or {}).get("recording") or {}
    dt = max(now - _number((previous or {}).get("timestamp_epoch"), now), 0.001)
    delta = bytes_now - _integer(prev_recording.get("bytes", 0))
    measured_rate = delta / dt if delta >= 0 else 0.0
    # The recorder API can retain the last run's byte/rate fields after a run
    # has ended.  Never present that stale value as a live write rate.
    capture_rate = (reported_rate or measured_rate) if active else 0.0

    usage = None
    try:
        usage = os.statvfs(root)
        available = usage.f_bavail * usage.f_frsize
        total = usage.f_blocks * usage.f_frsize
        used = total - usage.f_bfree * usage.f_frsize
    except OSError:
        available = _integer(_first(disk, "available_bytes", "free_bytes", default=0))
        total = _integer(_first(disk, "total_bytes", default=0))
        used = _integer(_first(disk, "used_bytes", default=max(total - available, 0)))

    hourly = capture_rate * 3600
    sessions = _session_list(history)
    session_rows: list[dict[str, Any]] = []
    today_raw = 0
    previous_sessions = {
        str(row.get("run_id", "")): row
        for row in ((previous or {}).get("sessions") or [])
        if isinstance(row, dict)
    }
    upload_rate_total = 0.0
    cpfs_rate_total = 0.0
    for session in sessions:
        sid = _session_id(session)
        raw = _integer(_first(session, "raw_bytes", "local_bytes", "recorded_bytes", default=0))
        today_raw += raw
        ret = _return_metrics(session)
        old = previous_sessions.get(sid, {})
        old_return = old.get("return") if isinstance(old, dict) else {}
        old_return = old_return if isinstance(old_return, dict) else {}
        upload_delta = ret["uploaded_bytes"] - _integer(old_return.get("uploaded_bytes", 0))
        cpfs_delta = ret["cpfs_downloaded_bytes"] - _integer(old_return.get("cpfs_downloaded_bytes", 0))
        ret["upload_rate_bytes_s"] = max(upload_delta, 0) / dt
        ret["cpfs_rate_bytes_s"] = max(cpfs_delta, 0) / dt
        upload_rate_total += ret["upload_rate_bytes_s"]
        cpfs_rate_total += ret["cpfs_rate_bytes_s"]
        session_rows.append(
            {
                "run_id": sid,
                "recording_status": _first(session, "recording_status", "status", default="unknown"),
                "started_at": _first(session, "started_at", "start_time", default=""),
                "ended_at": _first(session, "ended_at", "end_time", default=""),
                "raw_bytes": raw,
                "local_ready": bool(session.get("local_ready", session.get("LOCAL_READY", False))),
                "return": ret,
            }
        )

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "timestamp_epoch": now,
        "phase": status.get("phase", "unknown"),
        "active": active,
        "run_id": run_id,
        "recording": {
            "bytes": bytes_now,
            "duration_s": duration,
            "reported_rate_bytes_s": reported_rate,
            "measured_rate_bytes_s": measured_rate,
            "capture_rate_bytes_s": capture_rate,
            "capture_rate_mib_s": capture_rate / BYTES_PER_MIB,
            "projected_gb_per_hour": hourly / BYTES_PER_GB,
            "projected_gb_20min": capture_rate * 1200 / BYTES_PER_GB,
            "projected_gb_8h": capture_rate * 28800 / BYTES_PER_GB,
        },
        "disk": {
            "root": str(root),
            "total_bytes": total,
            "used_bytes": used,
            "available_bytes": available,
            "available_gb": available / BYTES_PER_GB,
            "used_percent": (used / total * 100) if total else 0.0,
            "api": disk,
        },
        "backlog": {
            "bytes": _integer(_first(disk, "backlog_bytes", default=0)),
            "gb": _integer(_first(disk, "backlog_bytes", default=0)) / BYTES_PER_GB,
            "blocked": bool(disk.get("blocked", False)),
            "auto_stop_reason": disk.get("auto_stop_reason", ""),
        },
        "topics": _topic_counts(status),
        "return_worker": status.get("return_worker", {}),
        "transfer": {
            "upload_rate_bytes_s": upload_rate_total,
            "upload_rate_mib_s": upload_rate_total / BYTES_PER_MIB,
            "cpfs_rate_bytes_s": cpfs_rate_total,
            "cpfs_rate_mib_s": cpfs_rate_total / BYTES_PER_MIB,
        },
        "today": {"session_count": len(session_rows), "raw_bytes": today_raw, "raw_gb": today_raw / BYTES_PER_GB},
        "sessions": session_rows,
    }


def _line(snapshot: dict[str, Any]) -> str:
    recording = snapshot["recording"]
    disk = snapshot["disk"]
    topics = snapshot["topics"]
    state = "RECORDING" if snapshot["active"] else str(snapshot["phase"]).upper()
    return (
        f"{snapshot['timestamp']} {state:<10} "
        f"run={snapshot['run_id'] or '-'} "
        f"size={recording['bytes'] / BYTES_PER_GB:8.3f} GB "
        f"rate={recording['capture_rate_mib_s']:6.2f} MiB/s "
        f"hour={recording['projected_gb_per_hour']:7.2f} GB "
        f"20m={recording['projected_gb_20min']:6.2f} GB "
        f"up={snapshot['transfer']['upload_rate_mib_s']:5.2f} MiB/s "
        f"cpfs={snapshot['transfer']['cpfs_rate_mib_s']:5.2f} MiB/s "
        f"free={disk['available_gb']:8.1f} GB "
        f"topics={topics['selected']}/{topics['ok']} ok"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only real-world recorder monitor")
    parser.add_argument("--api", default="http://127.0.0.1:8081")
    parser.add_argument("--root", default="/mnt/vln-external/vln-recordings")
    parser.add_argument("--output", default="/home/robot/flash/auto_pipeline/logs/recording_monitor")
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--history-interval", type=float, default=10.0)
    parser.add_argument("--timeout", type=float, default=4.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    jsonl = output / "snapshots.jsonl"
    latest = output / "latest.json"
    stop = False

    def request_stop(signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    history: dict[str, Any] = {}
    previous: dict[str, Any] | None = None
    next_history = 0.0
    while not stop:
        now = time.time()
        try:
            status = _get_json(args.api.rstrip("/") + "/api/status", args.timeout)
            if now >= next_history:
                try:
                    history = _get_json(args.api.rstrip("/") + "/api/history", args.timeout)
                except Exception as exc:  # history is supplemental; status remains useful
                    history = {"error": str(exc), "sessions": []}
                next_history = now + max(args.history_interval, args.interval)
            snapshot = _snapshot(status, history, Path(args.root), previous, now)
            with jsonl.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) + "\n")
            latest_tmp = latest.with_suffix(".tmp")
            latest_tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
            latest_tmp.replace(latest)
            print(_line(snapshot), flush=True)
            previous = snapshot
        except Exception as exc:
            error = {"timestamp": datetime.now(timezone.utc).isoformat(), "error": str(exc)}
            with (output / "errors.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(error, ensure_ascii=False) + "\n")
            print(f"{error['timestamp']} monitor_error={exc}", file=sys.stderr, flush=True)
        if args.once:
            break
        stop = stop or not _sleep(args.interval, lambda: stop)
    return 0


def _sleep(seconds: float, stopped: Any) -> bool:
    deadline = time.monotonic() + max(seconds, 0.1)
    while time.monotonic() < deadline:
        if stopped():
            return False
        time.sleep(min(0.5, deadline - time.monotonic()))
    return True


if __name__ == "__main__":
    raise SystemExit(main())
