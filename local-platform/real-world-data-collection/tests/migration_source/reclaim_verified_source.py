"""Reclaim only three explicitly authorized verified sessions; dry-run by default.

Run inside the robot container. Feed trusted CPFS verification evidence on stdin:
either an enriched MIGRATION_VERIFIED.json or an envelope with destination,
verification, and source_inventory. This script cannot authenticate that input;
the caller must obtain it from the canonical CPFS destination after verification.
No signals, recursive deletion, source-side audit files, or recorder API writes.
Partial cleanup deliberately cannot be resumed with the original inventory.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import select
import stat
import sys
import time
import urllib.request


OLD_RUNS = {"realworld_run_20260922_105214_8aa9e716", "rec_20260922_110742_1575c94d"}
THIRD_RUN = "rec_20260922_114527_79abaee5"
RUNS = OLD_RUNS | {THIRD_RUN}
SOURCE = Path("/home/robot/flash/recordings_auto/ex001_robot7/2026-09-22")
CPFS = Path("/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-22")
PROC = Path("/proc")
PRESERVE = {"episode.json", "return_status.json", "events.jsonl", "derive.log"}
WORKER_SCRIPT = "/home/robot/flash/auto_pipeline/robot_return_worker.py"
WORKER_ARGV = ["/home/robot/flash/.venv/bin/python", WORKER_SCRIPT,
               "--output", "/home/robot/flash/recordings_auto", "--poll", "5"]


class ReclaimError(Exception):
    pass


def emit(event, **values):
    print(json.dumps(dict(event=event, epoch=time.time(), **values), sort_keys=True), flush=True)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def relative_parts(value):
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ReclaimError("invalid inventory path")
    parts = value.split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        raise ReclaimError("unsafe inventory path")
    return parts


def checked_directory(path):
    path = Path(os.path.abspath(path))
    for ancestor in reversed([path] + list(path.parents)):
        info = ancestor.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ReclaimError("source ancestor is not a real directory")
        if getattr(info, "st_file_attributes", 0) & 0x400:
            raise ReclaimError("source ancestor is a reparse point")
    return path


def signature(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ReclaimError("source contains a non-regular file")
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "inode": info.st_ino}


def validate_evidence(evidence, run_id):
    if run_id not in RUNS or not isinstance(evidence, dict):
        raise ReclaimError("run is not one of the three explicitly authorized sessions")
    marker = evidence.get("verification", evidence)
    inventory = evidence.get("source_inventory", marker.get("source_inventory", marker.get("source")))
    destination = evidence.get("destination", marker.get("destination"))
    if destination != str(CPFS / run_id):
        raise ReclaimError("evidence does not name the canonical CPFS final directory")
    if (marker.get("status") != "verified" or marker.get("run_id") != run_id
            or marker.get("kind") not in {"migration_disk_verification", "robot_session_migration"}):
        raise ReclaimError("independent CPFS verification marker is missing or invalid")
    if (marker.get("source_removed", False) or marker.get("source_deleted", False)
            or marker.get("producer_ready", False)):
        raise ReclaimError("unexpected verification marker state")
    if not isinstance(inventory, dict) or inventory.get("run_id") != run_id:
        raise ReclaimError("verified source inventory is missing")
    if inventory.get("source") != str(SOURCE / run_id):
        raise ReclaimError("verified source path mismatch")
    if marker["kind"] == "migration_disk_verification":
        if (marker.get("scope") != "raw_copy_only" or marker.get("producer_ready") is not False
                or marker.get("source_inventory_sha256") != hashlib.sha256(canonical(inventory)).hexdigest()):
            raise ReclaimError("source inventory does not match the verified CPFS digest")
    files = inventory.get("files")
    if not isinstance(files, list) or not files or len(files) > 10000:
        raise ReclaimError("invalid verified inventory")
    expected = {}
    for row in files:
        if not isinstance(row, dict):
            raise ReclaimError("invalid inventory row")
        name = row.get("path")
        relative_parts(name)
        if name in expected:
            raise ReclaimError("duplicate inventory path")
        if (type(row.get("size")) is not int or row["size"] < 0
                or type(row.get("mtime_ns")) is not int
                or type(row.get("inode")) is not int or row["inode"] <= 0
                or not isinstance(row.get("sha256"), str)
                or re.fullmatch("[0-9a-f]{64}", row["sha256"]) is None):
            raise ReclaimError("invalid inventory size, timestamp, inode, or SHA256")
        expected[name] = {key: row[key] for key in ("size", "mtime_ns", "inode")}
    total = sum(row["size"] for row in expected.values())
    if inventory.get("total_bytes") != total:
        raise ReclaimError("inventory byte total mismatch")
    if marker["kind"] == "migration_disk_verification" and (
            marker.get("file_count") != len(expected) or marker.get("total_bytes") != total):
        raise ReclaimError("CPFS marker totals mismatch")
    if not {"LOCAL_READY", "episode.json", "raw/bag/metadata.yaml"}.issubset(expected):
        raise ReclaimError("closed recording markers are absent from verified inventory")
    return expected, destination


def validate_recorder_state(current, run_id=None):
    if not isinstance(current, dict):
        raise ReclaimError("recorder status is not an object")
    selected = current.get("session_dir")
    if not isinstance(selected, str) or not selected or not os.path.isabs(selected):
        raise ReclaimError("recorder current-session identity is unavailable")
    selected = os.path.normpath(selected)
    old_paths = [str(SOURCE / run) for run in OLD_RUNS]
    if (any(selected == path or selected.startswith(path + os.sep) for path in old_paths)
            or current.get("run_id") in OLD_RUNS):
        raise ReclaimError("recorder still selects an old migration session")
    third_path = str(SOURCE / THIRD_RUN)
    if run_id == THIRD_RUN and (selected == third_path or selected.startswith(third_path + os.sep)
                               or current.get("run_id") == THIRD_RUN):
        if (selected != third_path or current.get("run_id") != THIRD_RUN
                or current.get("phase") != "done" or current.get("error") != ""
                or current.get("recording") not in (None, False)):
            raise ReclaimError("third recorder selection is not the exact finished session")
    return {"phase": current.get("phase"), "session_dir": selected, "run_id": current.get("run_id")}


def active_guard(run_id=None):
    with urllib.request.urlopen("http://127.0.0.1:8081/api/status", timeout=8) as response:
        raw = response.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ReclaimError("recorder status exceeds size limit")
    return validate_recorder_state(json.loads(raw), run_id)


def worker_guard(pid):
    directory = PROC / str(pid)
    before = (directory / "stat").read_text()
    command = (directory / "cmdline").read_bytes().split(b"\0")
    args = [part.decode("utf-8", "strict") for part in command if part]
    output = str(SOURCE.parent.parent)
    if (WORKER_SCRIPT not in args or "--output" not in args
            or args.index("--output") + 1 >= len(args)
            or args[args.index("--output") + 1] != output):
        raise ReclaimError("paused-worker PID does not match the owned return worker")
    statuses = (directory / "status").read_text()
    match = re.search(r"^State:\s+(\S+)", statuses, re.MULTILINE)
    if match is None or match.group(1) != "T":
        raise ReclaimError("return worker is not stopped; refusing cleanup")
    after = (directory / "stat").read_text()
    for text in (before, after):
        fields = text[text.rfind(")") + 1:].split()
        if (pid != 70374 or text.split(" ", 1)[0] != "70374" or len(fields) < 20
                or fields[0] != "T" or int(fields[1]) != 70166
                or int(fields[19]) != 279833 or args != WORKER_ARGV):
            raise ReclaimError("paused-worker full identity changed")


def scan_source(session):
    session = checked_directory(session)
    device = session.stat().st_dev
    actual, directories = {}, []

    def walk_failed(error):
        raise ReclaimError("source directory could not be fully inspected") from error

    for current, names, filenames in os.walk(session, followlinks=False, onerror=walk_failed):
        current = checked_directory(current)
        for name in names:
            child = checked_directory(current / name)
            if child.stat().st_dev != device:
                raise ReclaimError("nested source mount is not authorized")
            directories.append(child.relative_to(session).as_posix())
        for name in filenames:
            path = current / name
            actual[path.relative_to(session).as_posix()] = signature(path)
            if path.stat().st_dev != device:
                raise ReclaimError("source file device mismatch")
    return actual, directories, device


def require_exact_source(session, expected):
    actual, directories, device = scan_source(session)
    if actual.keys() != expected.keys():
        raise ReclaimError("source file set changed or cleanup was already partially applied")
    for name, signature_ in expected.items():
        if actual[name] != signature_:
            raise ReclaimError("source signature changed: " + name)
    return directories, device


def open_holders(device, planned):
    """Inspect FD and mmap inode identities; inaccessible processes fail closed."""
    targets = {(device, row["inode"]) for row in planned.values()}
    holders = []
    for process in sorted(PROC.iterdir()):
        if not process.name.isdigit() or int(process.name) == os.getpid():
            continue
        try:
            if verified_exited_old_deriver(process):
                continue
            descriptors = list((process / "fd").iterdir())
            for descriptor in descriptors:
                try:
                    info = descriptor.stat()
                except FileNotFoundError:
                    continue  # Descriptor closed between enumeration and stat.
                if (info.st_dev, info.st_ino) in targets:
                    holders.append({"pid": int(process.name), "kind": "fd", "fd": descriptor.name})
            for line in (process / "maps").read_text().splitlines():
                fields = line.split(None, 5)
                if len(fields) < 5:
                    raise ReclaimError("unrecognized process maps entry")
                major, minor = fields[3].split(":")
                identity = (os.makedev(int(major, 16), int(minor, 16)), int(fields[4]))
                if identity in targets:
                    holders.append({"pid": int(process.name), "kind": "mmap"})
        except FileNotFoundError:
            if process.exists():
                raise ReclaimError("process remained present but could not be fully inspected")
        except PermissionError as exc:
            raise ReclaimError("cannot inspect process " + process.name) from exc
    return holders


def verified_exited_old_deriver(process):
    """Recognize only the pinned, already-exited historical exporter.

    Its stopped parent deliberately cannot reap it without resuming the old
    worker. A Linux zombie's fd directory may be inaccessible. Such denial is
    accepted ONLY with an exited pidfd, exact identity, empty cmdline/maps and
    zero address space before and after; all unrelated permission errors fail.
    """
    if process.name != "186276":
        return False

    def identity():
        text = (process / "stat").read_text()
        fields = text[text.rfind(")") + 1:].split()
        if text.split(" ", 1)[0] != "186276" or len(fields) < 22:
            raise ReclaimError("old exporter stat cannot be parsed")
        return (fields[0], int(fields[1]), int(fields[19]), int(fields[20]), int(fields[21]))

    expected = ("Z", 70374, 376485, 0, 0)
    before = identity()
    if before[0] != "Z":
        return False
    if before != expected or not callable(getattr(os, "pidfd_open", None)):
        raise ReclaimError("old exporter zombie identity or pidfd support changed")
    pinned = os.pidfd_open(186276, 0)
    try:
        if not select.select([pinned], [], [], 0)[0] or identity() != before:
            raise ReclaimError("old exporter has not conclusively exited")
        if (process / "cmdline").read_bytes() or (process / "maps").read_bytes():
            raise ReclaimError("exited exporter still exposes commands or mappings")
        fd_permission_limited = False
        try:
            if list((process / "fd").iterdir()):
                raise ReclaimError("exited exporter still has open descriptors")
        except PermissionError:
            fd_permission_limited = True  # This exact exited pidfd only.
        if identity() != before or not select.select([pinned], [], [], 0)[0]:
            raise ReclaimError("old exporter exit identity changed during inspection")
        if fd_permission_limited:
            emit("pinned_exited_zombie_fd_eacces", pid=186276, start_ticks=376485,
                 parent_pid=70374, maps_empty=True, cmdline_empty=True,
                 exited_pidfd=True, fd_directory_checked_empty=False)
        return True
    finally:
        os.close(pinned)


def disk_space(session):
    value = os.statvfs(session)
    return {"available_bytes": value.f_bavail * value.f_frsize,
            "filesystem_free_bytes": value.f_bfree * value.f_frsize}


def unlink_known(session, name, expected):
    """Use no-follow directory descriptors, then unlink this exact known entry."""
    checked_directory(session)
    parts = relative_parts(name)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(session, flags)
    try:
        device = os.fstat(descriptor).st_dev
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            if os.fstat(descriptor).st_dev != device:
                raise ReclaimError("delete parent changed filesystem")
        info = os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)
        actual = {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "inode": info.st_ino}
        if not stat.S_ISREG(info.st_mode) or info.st_dev != device or actual != expected:
            raise ReclaimError("delete target changed after validation")
        os.unlink(parts[-1], dir_fd=descriptor)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def remove_empty_known_directory(session, name):
    parts = relative_parts(name)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(checked_directory(session), flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        info = os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or info.st_dev != os.fstat(descriptor).st_dev:
            raise ReclaimError("empty-directory target changed")
        os.rmdir(parts[-1], dir_fd=descriptor)  # Nonempty directories fail; never recurse.
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def reclaim(evidence, run_id, worker_pid, apply=False):
    expected, destination = validate_evidence(evidence, run_id)
    session = SOURCE / run_id
    worker_guard(worker_pid)
    current = active_guard(run_id)
    directories, device = require_exact_source(session, expected)
    root_inode = session.stat().st_ino

    def source_root_guard():
        info = checked_directory(session).stat()
        if (info.st_dev, info.st_ino) != (device, root_inode):
            raise ReclaimError("source root mount or directory identity changed")

    episode = json.loads((session / "episode.json").read_text())
    if (episode.get("recording_status") != "completed" or episode.get("episode_id") != run_id
            or episode.get("robot_id") != "ex001_robot7"):
        raise ReclaimError("source episode is not the verified completed recording")
    if run_id == THIRD_RUN and (not isinstance(episode.get("ended_at"), str)
                               or not episode["ended_at"].strip()):
        raise ReclaimError("third recording has no completed end timestamp")
    preserved = {name: row for name, row in expected.items() if name in PRESERVE}
    planned = {name: row for name, row in expected.items() if name not in PRESERVE}
    holders = open_holders(device, planned)
    if holders:
        emit("blocked_open_handles", run_id=run_id, holders=holders)
        raise ReclaimError("planned source files are still open or mapped")
    before = disk_space(session)
    emit("reclaim_plan", run_id=run_id, apply=apply, destination=destination,
         delete_files=len(planned), delete_logical_bytes=sum(row["size"] for row in planned.values()),
         preserve_files=sorted(preserved), disk_before=before, recorder=current)
    if not apply:
        return
    if os.name != "posix":
        raise ReclaimError("apply requires Linux directory-descriptor operations")
    removed, logical_bytes, attempted_path = [], 0, None
    remaining = dict(expected)
    try:
        # Repeat every authority/state check immediately before the first unlink.
        worker_guard(worker_pid)
        active_guard(run_id)
        source_root_guard()
        require_exact_source(session, remaining)
        if open_holders(device, planned):
            raise ReclaimError("source files became open before cleanup")
        for name in ["LOCAL_READY"] + sorted(set(planned) - {"LOCAL_READY"}):
            worker_guard(worker_pid)
            active_guard(run_id)
            source_root_guard()
            require_exact_source(session, remaining)
            attempted_path = name
            emit("source_file_unlinking", run_id=run_id, path=name)
            unlink_known(session, name, remaining[name])
            logical_bytes += remaining.pop(name)["size"]
            removed.append(name)
            emit("source_file_unlinked", run_id=run_id, path=name, removed_files=len(removed),
                 removed_logical_bytes=logical_bytes)
        active_guard(run_id)
        source_root_guard()
        require_exact_source(session, preserved)
        for name in sorted(directories, key=lambda value: (value.count("/"), value), reverse=True):
            remove_empty_known_directory(session, name)
        after = disk_space(session)
        emit("reclaim_complete", run_id=run_id, destination=destination,
             removed_files=len(removed), removed_logical_bytes=logical_bytes,
             preserved_files=sorted(preserved), local_ready_removed=True,
             disk_before=before, disk_after=after,
             available_bytes_delta=after["available_bytes"] - before["available_bytes"],
             source_session_directory_retained=True)
    except Exception:
        emit("reclaim_stopped", run_id=run_id, removed_files=removed,
             removed_logical_bytes=logical_bytes, partial_cleanup=bool(removed) or attempted_path is not None,
             last_attempted_path=attempted_path,
             automatic_retry_allowed=False)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, choices=sorted(RUNS))
    parser.add_argument("--paused-worker-pid", required=True, type=int)
    parser.add_argument("--apply", action="store_true", help="unlink the exact verified plan; default only inspects")
    args = parser.parse_args()
    try:
        evidence = json.load(sys.stdin)
        reclaim(evidence, args.run_id, args.paused_worker_pid, args.apply)
    except Exception as exc:
        emit("reclaim_refused_or_stopped", error_type=type(exc).__name__, error=str(exc),
             automatic_retry_allowed=False)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
