#!/usr/bin/env python3
"""Close one identified, paused old exporter only after trusted CPFS reverify.

Default is dry-run. Stdin must be the local controller's trusted envelope:
{status: "verified_only", cpfs_reverified: true, verification: ENRICHED_MARKER}.
This helper does not authenticate the envelope or contact CPFS. The controller
must obtain it from the current canonical CPFS reread, not from source metadata.
Only --apply permits one SIGKILL through a pinned pidfd. No files are changed,
no other process is signaled, and the paused parent is never continued.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import sys
import time
import urllib.request


RUN_ID = "realworld_run_20260922_105214_8aa9e716"
SECOND_RUN = "rec_20260922_110742_1575c94d"
THIRD_RUN = "rec_20260922_114527_79abaee5"
SOURCE = Path("/home/robot/flash/recordings_auto/ex001_robot7/2026-09-22")
CPFS = Path("/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-22")
PROC = Path("/proc")
PARENT_PID, PARENT_PPID, PARENT_START = 70374, 70166, 279833
TARGET_PID, TARGET_START = 186276, 376485
PARENT_ARGV = ["/home/robot/flash/.venv/bin/python",
               "/home/robot/flash/auto_pipeline/robot_return_worker.py",
               "--output", "/home/robot/flash/recordings_auto", "--poll", "5"]
TARGET_ARGV = ["/usr/bin/python3", "/home/robot/flash/auto_pipeline/derive_multimodal.py",
               "--session", str(SOURCE / RUN_ID), "--depth-keyframe-interval-s", "2",
               "--depth-max-frames", "30"]
JSON_LIMIT = 8 * 1024 * 1024


class CloseError(Exception):
    def __init__(self, message, signal_sent=False):
        super().__init__(message)
        self.signal_sent = signal_sent


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def safe_parts(name):
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        raise CloseError("invalid inventory path")
    parts = name.split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        raise CloseError("unsafe inventory path")
    return parts


def validate_evidence(evidence):
    if (not isinstance(evidence, dict) or evidence.get("status") != "verified_only"
            or evidence.get("cpfs_reverified") is not True):
        raise CloseError("trusted current CPFS reverify envelope is required")
    marker = evidence.get("verification")
    if (not isinstance(marker, dict) or marker.get("schema_version") != 1
            or marker.get("kind") != "migration_disk_verification"
            or marker.get("status") != "verified" or marker.get("run_id") != RUN_ID
            or marker.get("destination") != str(CPFS / RUN_ID)
            or marker.get("scope") != "raw_copy_only" or marker.get("producer_ready") is not False
            or marker.get("source_deleted") is not False or marker.get("source_removed", False)
            or marker.get("playback_ready") is not False or marker.get("current_reverified") is not True):
        raise CloseError("current first-recording CPFS verification marker is invalid")
    inventory = marker.get("source_inventory")
    if (not isinstance(inventory, dict) or inventory.get("schema_version") != 1
            or inventory.get("run_id") != RUN_ID or inventory.get("robot_id") != "ex001_robot7"
            or inventory.get("date") != "2026-09-22" or inventory.get("source") != str(SOURCE / RUN_ID)
            or marker.get("source_inventory_sha256") != hashlib.sha256(canonical(inventory)).hexdigest()):
        raise CloseError("verified inventory identity or canonical SHA256 mismatch")
    rows = inventory.get("files")
    if not isinstance(rows, list) or not rows or len(rows) > 10000:
        raise CloseError("invalid verified file inventory")
    expected = {}
    for row in rows:
        if not isinstance(row, dict):
            raise CloseError("invalid verified inventory entry")
        name = row.get("path")
        safe_parts(name)
        if (name in expected or type(row.get("size")) is not int or row["size"] < 0
                or type(row.get("mtime_ns")) is not int
                or type(row.get("inode")) is not int or row["inode"] <= 0
                or not isinstance(row.get("sha256"), str)
                or re.fullmatch("[0-9a-f]{64}", row["sha256"]) is None):
            raise CloseError("invalid inventory size, mtime, inode, SHA256, or duplicate path")
        expected[name] = {key: row[key] for key in ("size", "mtime_ns", "inode")}
    total = sum(row["size"] for row in expected.values())
    for value in (inventory.get("total_bytes"), marker.get("total_bytes"), marker.get("current_reverified_bytes")):
        if type(value) is not int or value != total:
            raise CloseError("CPFS verification byte totals mismatch")
    for value in (marker.get("file_count"), marker.get("current_reverified_files")):
        if type(value) is not int or value != len(expected):
            raise CloseError("CPFS verification file counts mismatch")
    epoch = marker.get("current_reverified_epoch")
    if type(epoch) not in (int, float) or not -5 <= time.time() - epoch <= 600:
        raise CloseError("CPFS reverify proof is stale, missing, or has an invalid timestamp")
    if not {"LOCAL_READY", "episode.json", "raw/bag/metadata.yaml"}.issubset(expected):
        raise CloseError("verified closed-recording evidence is missing")
    return expected, marker


def checked_directory(path):
    path = Path(os.path.abspath(path))
    for ancestor in reversed([path] + list(path.parents)):
        info = ancestor.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise CloseError("source ancestor is not a real directory")
    return path


def file_signature(info):
    if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise CloseError("source entry is not a regular file")
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "inode": info.st_ino}


def source_guard(expected, root_identity=None):
    root = checked_directory(SOURCE / RUN_ID)
    info = root.stat()
    identity = (info.st_dev, info.st_ino)
    if root_identity is not None and root_identity != identity:
        raise CloseError("source directory identity changed")
    actual = {}

    def walk_error(error):
        raise CloseError("source file set could not be fully inspected") from error

    for current, directories, names in os.walk(root, followlinks=False, onerror=walk_error):
        current = checked_directory(current)
        for name in directories:
            if checked_directory(current / name).stat().st_dev != identity[0]:
                raise CloseError("nested source mount is not authorized")
        for name in names:
            path = current / name
            value = path.lstat()
            if value.st_dev != identity[0]:
                raise CloseError("source file device changed")
            actual[path.relative_to(root).as_posix()] = file_signature(value)
    if actual != expected:
        raise CloseError("source file set, size, mtime, or inode differs from verified inventory")
    episode = json.loads((root / "episode.json").read_text())
    if (episode.get("recording_status") != "completed" or episode.get("episode_id") != RUN_ID
            or episode.get("robot_id") != "ex001_robot7"):
        raise CloseError("source recording is not the completed first recording")
    return identity


def active_guard():
    with urllib.request.urlopen("http://127.0.0.1:8081/api/status", timeout=8) as response:
        raw = response.read(JSON_LIMIT + 1)
    if len(raw) > JSON_LIMIT:
        raise CloseError("recorder status exceeds size limit")
    current = json.loads(raw)
    selected = current.get("session_dir")
    if not isinstance(selected, str) or not selected or not os.path.isabs(selected):
        raise CloseError("current recorder session identity is unavailable")
    selected = os.path.normpath(selected)
    protected_old = [str(SOURCE / name) for name in (RUN_ID, SECOND_RUN)]
    if (current.get("run_id") in (RUN_ID, SECOND_RUN)
            or any(selected == path or selected.startswith(path + os.sep) for path in protected_old)):
        raise CloseError("recorder currently selects an old migration session")
    return {"phase": current.get("phase"), "session_dir": selected, "run_id": current.get("run_id")}


def parse_proc_stat(raw, pid):
    end = raw.rfind(")")
    if end < 0 or raw.split(" ", 1)[0] != str(pid):
        raise CloseError("invalid process stat identity")
    fields = raw[end + 1:].split()
    if len(fields) < 20:
        raise CloseError("incomplete process stat")
    return {"pid": pid, "state": fields[0], "ppid": int(fields[1]), "startticks": int(fields[19])}


def read_process(pid):
    directory = PROC / str(pid)
    try:
        before = parse_proc_stat((directory / "stat").read_text(), pid)
        args = [] if before["state"] == "Z" else [part.decode("utf-8", "strict")
                 for part in (directory / "cmdline").read_bytes().split(b"\0") if part]
        after = parse_proc_stat((directory / "stat").read_text(), pid)
    except FileNotFoundError:
        if directory.exists():
            raise CloseError("process remained present but could not be fully inspected")
        return None
    if before != after:
        raise CloseError("process identity or state changed during inspection")
    return dict(after, argv=args)


def parent_guard():
    info = read_process(PARENT_PID)
    if (info is None or info["state"] != "T" or info["ppid"] != PARENT_PPID
            or info["startticks"] != PARENT_START or info["argv"] != PARENT_ARGV):
        raise CloseError("parent PID, PPID, startticks, stopped state, or complete argv changed")
    return info


def target_guard():
    info = read_process(TARGET_PID)
    if info is None:
        return None
    if info["startticks"] != TARGET_START or info["ppid"] != PARENT_PID:
        raise CloseError("target PID was reused or parent identity changed")
    if info["state"] == "Z":
        return info
    if info["state"] != "T" or info["argv"] != TARGET_ARGV:
        raise CloseError("target stopped state or complete argv changed")
    return info


def fd_guard(expected, device, current):
    session = str(SOURCE / RUN_ID)
    first_bags = {session + "/" + name: row for name, row in expected.items()
                  if name.startswith("raw/bag/") and name.endswith((".db3", ".mcap"))}
    if not first_bags:
        raise CloseError("verified first recording has no expected raw bag")
    forbidden = (str(SOURCE / THIRD_RUN), current["session_dir"])
    held = []
    for descriptor in sorted((PROC / str(TARGET_PID) / "fd").iterdir()):
        if not descriptor.name.isdigit():
            raise CloseError("unexpected process FD entry")
        link = os.readlink(descriptor)
        clean = link.removesuffix(" (deleted)")
        if (any(clean == path or clean.startswith(path + "/") for path in forbidden)
                or (clean.startswith(str(SOURCE) + "/") and not clean.startswith(session + "/"))):
            raise CloseError("old exporter holds a descriptor in another recording")
        value = descriptor.stat()
        if clean in first_bags:
            if link != clean or value.st_dev != device or file_signature(value) != first_bags[clean]:
                raise CloseError("old exporter's bag descriptor differs from verified source inode")
            held.append({"fd": int(descriptor.name), "path": clean, "inode": value.st_ino})
    if not held:
        raise CloseError("old exporter does not hold an expected first-recording bag FD")
    return held


def pidfd_supported():
    return callable(getattr(os, "pidfd_open", None)) and callable(getattr(signal, "pidfd_send_signal", None))


def wait_pidfd_closed(pidfd, seconds=10):
    deadline = time.monotonic() + min(10, max(0, seconds))
    while True:
        remaining = max(0, deadline - time.monotonic())
        try:
            ready, _, _ = select.select([pidfd], [], [], remaining)
            return bool(ready)
        except InterruptedError:
            if time.monotonic() >= deadline:
                return False


def close_old_deriver(evidence, apply=False):
    expected, marker = validate_evidence(evidence)
    root_identity = source_guard(expected)
    current = active_guard()
    parent_guard()
    target = target_guard()
    result = {"run_id": RUN_ID, "pid": TARGET_PID, "parent_pid": PARENT_PID,
              "destination": marker["destination"], "apply": apply,
              "signal_sent": False, "closed": False, "source_modified": False,
              "parent_signaled": False, "recorder": current}
    if target is None or target["state"] == "Z":
        return dict(result, status="closed", closed=True, reason="already_gone_or_zombie")
    held = fd_guard(expected, root_identity[0], current)
    result["held_first_bags"] = held
    result["pidfd_available"] = pidfd_supported()
    if not apply:
        return dict(result, status="validated_dry_run", would_send="SIGKILL")
    if not pidfd_supported():
        raise CloseError("pidfd APIs unavailable; apply refuses a numeric-PID fallback")
    try:
        pidfd = os.pidfd_open(TARGET_PID, 0)
    except ProcessLookupError:
        return dict(result, status="closed", closed=True, reason="exited_before_pidfd_open")
    try:
        # Recheck the complete authority/state chain after pinning the process.
        validate_evidence(evidence)
        source_guard(expected, root_identity)
        current = active_guard()
        parent_guard()
        target = target_guard()
        if target is None or target["state"] == "Z":
            return dict(result, status="closed", closed=True, reason="exited_after_pidfd_open")
        fd_guard(expected, root_identity[0], current)
        parent_guard()
        target = target_guard()
        if target is None or target["state"] == "Z":
            return dict(result, status="closed", closed=True, reason="exited_before_final_signal_guard")
        try:
            signal.pidfd_send_signal(pidfd, signal.SIGKILL, None, 0)
        except ProcessLookupError:
            return dict(result, status="closed", closed=True, reason="exited_before_signal")
        result["signal_sent"] = True
        try:
            closed = wait_pidfd_closed(pidfd)
        except Exception as exc:
            raise CloseError("pidfd closure observation failed after SIGKILL", signal_sent=True) from exc
        return dict(result, status="closed" if closed else "not_closed", closed=closed,
                    reason="pidfd_exit_observed" if closed else "ten_second_wait_expired")
    finally:
        os.close(pidfd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="send SIGKILL only to the guarded old exporter via pidfd")
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(JSON_LIMIT + 1)
        if len(raw) > JSON_LIMIT:
            raise CloseError("verification envelope exceeds size limit")
        result = close_old_deriver(json.loads(raw), args.apply)
    except Exception as exc:
        detail = str(exc) if isinstance(exc, CloseError) else type(exc).__name__
        result = {"status": "refused", "pid": TARGET_PID, "closed": False,
                  "signal_sent": getattr(exc, "signal_sent", False), "error": detail,
                  "source_modified": False, "parent_signaled": False}
        print(json.dumps(result, sort_keys=True), flush=True)
        return 1
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0 if result["closed"] or not args.apply else 2


if __name__ == "__main__":
    sys.exit(main())
