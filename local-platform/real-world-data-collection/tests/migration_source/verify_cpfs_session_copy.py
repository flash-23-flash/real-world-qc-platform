"""Read-only re-verification of a canonical, published CPFS migration copy."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time


RUNS = {"realworld_run_20260922_105214_8aa9e716", "rec_20260922_110742_1575c94d",
        "rec_20260922_114527_79abaee5"}
CPFS = Path("/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-22")
SOURCE = "/home/robot/flash/recordings_auto/ex001_robot7/2026-09-22"
MARKERS = {"MIGRATION_COPY.json", "MIGRATION_VERIFIED.json"}
JSON_LIMIT = 8 * 1024 * 1024


class VerificationError(Exception):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def checked_directory(path):
    path = Path(os.path.abspath(path))
    for ancestor in reversed([path] + list(path.parents)):
        info = ancestor.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise VerificationError("CPFS ancestor is not a real directory")
    return path


def safe_parts(name):
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        raise VerificationError("invalid inventory path")
    parts = name.split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts) or parts[0] in MARKERS:
        raise VerificationError("unsafe inventory path")
    return parts


def identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def path_identity(info):
    # Windows Python exposes different ctime semantics through path/FD queries.
    # Linux CPFS retains the full ctime check; FD-before/after always does too.
    value = identity(info)
    return value if os.name != "nt" else value[:4] + value[5:]


def regular_open(path):
    checked_directory(path.parent)
    before = path.lstat()
    if (not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
            or getattr(before, "st_file_attributes", 0) & 0x400):
        raise VerificationError("CPFS entry is not a regular file")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    after = os.fstat(descriptor)
    if not stat.S_ISREG(after.st_mode) or path_identity(before) != path_identity(after):
        os.close(descriptor)
        raise VerificationError("CPFS entry changed during open: " + str(path)
                                + "; path_identity=" + repr(path_identity(before))
                                + "; fd_identity=" + repr(path_identity(after)))
    return os.fdopen(descriptor, "rb")


def read_marker(path):
    with regular_open(path) as stream:
        before = os.fstat(stream.fileno())
        raw = stream.read(JSON_LIMIT + 1)
        if identity(before) != identity(os.fstat(stream.fileno())):
            raise VerificationError("verification marker changed during read")
    if len(raw) > JSON_LIMIT:
        raise VerificationError("verification marker exceeds JSON size limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise VerificationError("verification marker is not an object")
    return value


def validate_marker(marker, run_id, destination):
    if (run_id not in RUNS or marker.get("schema_version") != 1
            or marker.get("kind") != "migration_disk_verification" or marker.get("status") != "verified"
            or marker.get("run_id") != run_id or marker.get("destination") != str(destination)
            or marker.get("scope") != "raw_copy_only" or marker.get("producer_ready") is not False
            or marker.get("source_deleted") is not False or marker.get("source_removed", False)):
        raise VerificationError("canonical published verification marker is invalid")
    inventory = marker.get("source_inventory")
    if (not isinstance(inventory, dict) or inventory.get("schema_version") != 1
            or inventory.get("run_id") != run_id or inventory.get("robot_id") != "ex001_robot7"
            or inventory.get("date") != "2026-09-22" or inventory.get("source") != SOURCE + "/" + run_id
            or marker.get("source_inventory_sha256") != hashlib.sha256(canonical(inventory)).hexdigest()):
        raise VerificationError("source inventory identity or canonical SHA256 mismatch")
    rows = inventory.get("files")
    if not isinstance(rows, list) or not rows or len(rows) > 10000:
        raise VerificationError("invalid verified source inventory")
    expected = {}
    for row in rows:
        if not isinstance(row, dict):
            raise VerificationError("invalid inventory row")
        name = row.get("path")
        safe_parts(name)
        if (name in expected or type(row.get("size")) is not int or row["size"] < 0
                or type(row.get("mtime_ns")) is not int or type(row.get("inode")) is not int or row["inode"] <= 0
                or not isinstance(row.get("sha256"), str) or re.fullmatch("[0-9a-f]{64}", row["sha256"]) is None):
            raise VerificationError("invalid or duplicate source inventory entry")
        expected[name] = row
    total = sum(row["size"] for row in expected.values())
    if (inventory.get("total_bytes") != total or marker.get("total_bytes") != total
            or marker.get("file_count") != len(expected)):
        raise VerificationError("verified inventory totals mismatch")
    if not {"episode.json", "LOCAL_READY", "raw/bag/metadata.yaml"}.issubset(expected):
        raise VerificationError("closed recording evidence is absent from the inventory")
    return expected


def current_files(root):
    names = set()

    def walk_error(error):
        raise VerificationError("cannot fully inspect CPFS copy") from error

    for current, directories, files in os.walk(root, followlinks=False, onerror=walk_error):
        current = checked_directory(current)
        for name in directories:
            checked_directory(current / name)
        for name in files:
            path = current / name
            with regular_open(path):
                pass
            relative = path.relative_to(root).as_posix()
            if relative not in MARKERS:
                names.add(relative)
    return names


def verify(run_id, progress=None):
    if run_id not in RUNS:
        raise VerificationError("run is outside the three explicitly authorized sessions")
    root = checked_directory(CPFS / run_id)
    root_before = (root.stat().st_dev, root.stat().st_ino)
    marker = read_marker(root / "MIGRATION_VERIFIED.json")
    expected = validate_marker(marker, run_id, root)
    if current_files(root) != set(expected):
        raise VerificationError("CPFS file inventory differs from the verified source")
    count, total, last = 0, 0, time.monotonic()
    verified_identities = {}
    for name, row in sorted(expected.items()):
        digest = hashlib.sha256()
        with regular_open(root.joinpath(*safe_parts(name))) as stream:
            before = os.fstat(stream.fileno())
            if before.st_size != row["size"] or before.st_mtime_ns != row["mtime_ns"]:
                raise VerificationError("CPFS file size or mtime differs: " + name)
            while True:
                block = stream.read(4 * 1024 * 1024)
                if not block:
                    break
                digest.update(block)
                total += len(block)
                if progress is not None and time.monotonic() - last >= 5:
                    progress(dict(event="cpfs_reverify_progress", run_id=run_id, files=count,
                                  bytes=total, current_file=name))
                    last = time.monotonic()
            if identity(before) != identity(os.fstat(stream.fileno())):
                raise VerificationError("CPFS file changed during reread: " + name)
            verified_identities[name] = path_identity(before)
        if digest.hexdigest() != row["sha256"]:
            raise VerificationError("CPFS full-file SHA256 differs: " + name)
        count += 1
    if (current_files(root) != set(expected) or read_marker(root / "MIGRATION_VERIFIED.json") != marker
            or (root.stat().st_dev, root.stat().st_ino) != root_before):
        raise VerificationError("CPFS publication changed during verification")
    for name, expected_identity in verified_identities.items():
        if path_identity(root.joinpath(*safe_parts(name)).lstat()) != expected_identity:
            raise VerificationError("CPFS file changed after its reread: " + name)
    result = dict(marker, current_reverified=True, current_reverified_epoch=time.time(),
                  current_reverified_files=count, current_reverified_bytes=total)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, choices=sorted(RUNS))
    args = parser.parse_args()
    try:
        marker = verify(args.run_id, lambda row: print(json.dumps(row), flush=True))
        print(json.dumps(dict(event="cpfs_reverified", marker=marker)), flush=True)
        return 0
    except Exception as exc:
        detail = str(exc) if isinstance(exc, VerificationError) else type(exc).__name__
        print(json.dumps(dict(event="cpfs_verification_failed", error=detail)), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
