#!/usr/bin/env python3
"""Receive one uncompressed GNU/PAX tar into an exclusive staging directory.

Receive: tar --format=posix -C PARENT -cf - -- RUN | python3 THIS --dest NEW --run-id RUN
Verify:  python3 THIS --dest NEW --run-id RUN --verify

Verification rereads every file; it never promotes, deletes, or writes readiness
markers. The caller must additionally check the tar producer's exit status and
compare this inventory with an independent, stable source inventory.
"""

import argparse
from decimal import Decimal, ROUND_FLOOR
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tarfile
import time


MARKER = "MIGRATION_COPY.json"
CHUNK = 4 * 1024 * 1024


class ReceiverError(Exception):
    pass


def emit(value, stream=sys.stderr):
    print(json.dumps(value, ensure_ascii=True, sort_keys=True), file=stream, flush=True)


def checked_directory(path):
    """Check every existing ancestor without resolving away symlinks."""
    path = Path(os.path.abspath(os.fspath(path)))
    for entry in reversed([path] + list(path.parents)):
        info = entry.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise ReceiverError("directory ancestor is not a real directory: %s" % entry)
        if getattr(info, "st_file_attributes", 0) & 0x400:
            raise ReceiverError("directory ancestor is a reparse point: %s" % entry)
    return path


def safe_parts(name, run_id, directory=False):
    if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
        raise ReceiverError("invalid archive path: %r" % name)
    if directory:
        name = name.rstrip("/")
    parts = name.split("/")
    if any(p in ("", ".", "..") or ":" in p for p in parts):
        raise ReceiverError("unsafe archive path: %r" % name)
    if parts[0] != run_id:
        raise ReceiverError("unexpected archive root: %r" % name)
    if len(parts) >= 2 and parts[1] == MARKER:
        raise ReceiverError("source collides with staging marker: %r" % name)
    return parts


def mtime_ns(member):
    raw = member.pax_headers.get("mtime", member.mtime)
    value = Decimal(str(raw))
    if not value.is_finite():
        raise ReceiverError("nonfinite mtime: %r" % raw)
    return int((value * 1000000000).to_integral_value(rounding=ROUND_FLOOR))


def fsync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def open_regular(path, writing=False):
    checked_directory(path.parent)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL) if writing else os.O_RDONLY
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if not writing:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode):
            raise ReceiverError("not a regular file: %s" % path)
    fd = os.open(path, flags, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise ReceiverError("not a regular file: %s" % path)
    if not writing and (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
        os.close(fd)
        raise ReceiverError("file changed while opening: %s" % path)
    return os.fdopen(fd, "wb" if writing else "rb")


class Progress:
    def __init__(self, mode, run_id):
        self.mode, self.run_id = mode, run_id
        self.total, self.files = 0, 0
        self.start = self.last = time.monotonic()

    def report(self, path=None, force=False):
        now = time.monotonic()
        if force or now - self.last >= 5:
            emit({"event": "progress", "mode": self.mode, "run_id": self.run_id,
                  "bytes": self.total, "files": self.files, "current_file": path,
                  "elapsed_seconds": round(now - self.start, 3)})
            self.last = now


class TailReader:
    """Retain tarfile's read-ahead so the two zero trailer blocks can be checked."""
    def __init__(self, stream):
        self.stream, self.count, self.tail = stream, 0, b""

    def read(self, size):
        chunk = self.stream.read(size)
        self.count += len(chunk)
        self.tail = (self.tail + chunk)[-32768:]
        return chunk

    def finish(self, data_end):
        start = data_end - (self.count - len(self.tail))
        if start < 0 or start > len(self.tail) or any(self.tail[start:]):
            raise ReceiverError("invalid tar trailer or unexpected trailing archive data")
        while True:
            chunk = self.read(CHUNK)
            if not chunk:
                break
            if any(chunk):
                raise ReceiverError("nonzero data follows tar end marker")
        if self.count - data_end < 1024 or self.count % 512:
            raise ReceiverError("tar stream is truncated: missing complete end markers")


def receive(dest, run_id, stream):
    dest = Path(os.path.abspath(os.fspath(dest)))
    checked_directory(dest.parent)
    os.mkdir(dest, 0o700)  # Deliberately no exist_ok, resume, or cleanup on failure.
    root = dest / run_id
    progress = Progress("receive", run_id)
    files, directories, seen = [], [], set()
    reader = TailReader(stream)
    with tarfile.open(fileobj=reader, mode="r|") as archive:
        for member in archive:
            if member.type not in (tarfile.DIRTYPE, tarfile.REGTYPE, tarfile.AREGTYPE):
                raise ReceiverError("unsupported archive member type: %r" % member.name)
            if member.issparse() or any(k.startswith("GNU.sparse") for k in member.pax_headers):
                raise ReceiverError("sparse archive members are not supported")
            is_dir = member.isdir()
            parts = safe_parts(member.name, run_id, is_dir)
            normalized = "/".join(parts)
            if normalized in seen:
                raise ReceiverError("duplicate archive member: %s" % normalized)
            if not seen and (len(parts) != 1 or not is_dir):
                raise ReceiverError("first tar member must be the run directory")
            seen.add(normalized)
            target = dest.joinpath(*parts)
            checked_directory(target.parent)
            relative = "/".join(parts[1:]) or "."
            entry = {"path": relative, "mtime_ns": mtime_ns(member),
                     "mode": member.mode & 0o7777}
            if is_dir:
                if member.size != 0:
                    raise ReceiverError("directory has nonzero payload: %s" % normalized)
                os.mkdir(target, 0o700)
                directories.append(entry)
                continue
            if len(parts) == 1 or member.size < 0:
                raise ReceiverError("invalid regular file: %s" % normalized)
            source = archive.extractfile(member)
            if source is None:
                raise ReceiverError("missing file payload: %s" % normalized)
            digest, copied = hashlib.sha256(), 0
            with source, open_regular(target, writing=True) as output:
                while True:
                    block = source.read(CHUNK)
                    if not block:
                        break
                    output.write(block)
                    digest.update(block)
                    copied += len(block)
                    progress.total += len(block)
                    progress.report(relative)
                if copied != member.size:
                    raise ReceiverError("short file payload: %s" % normalized)
                output.flush()
                os.utime(target, ns=(entry["mtime_ns"], entry["mtime_ns"]))
                os.chmod(target, entry["mode"] & 0o777)
                os.fsync(output.fileno())
                stored = os.fstat(output.fileno())
                if stored.st_size != copied or stored.st_mtime_ns != entry["mtime_ns"]:
                    raise ReceiverError("filesystem did not preserve file size/mtime: %s" % relative)
            entry.update(size=copied, sha256=digest.hexdigest())
            files.append(entry)
            progress.files += 1
        end = archive.offset
    reader.finish(end)
    if not seen:
        raise ReceiverError("empty archive")
    manifest = {"schema_version": 1, "kind": "staging_copy", "run_id": run_id,
                "status": "stream_received_pending_independent_verification",
                "hash_algorithm": "sha256", "file_count": len(files),
                "total_bytes": progress.total,
                "files": sorted(files, key=lambda f: f["path"]),
                "directories": sorted(directories, key=lambda d: d["path"])}
    with open_regular(root / MARKER, writing=True) as output:
        output.write((json.dumps(manifest, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode("utf-8"))
        output.flush()
        os.fsync(output.fileno())
    # Restore directory metadata after the marker and children have been created.
    for entry in sorted(directories, key=lambda d: d["path"].count("/"), reverse=True):
        target = root if entry["path"] == "." else root.joinpath(*entry["path"].split("/"))
        checked_directory(target)
        os.utime(target, ns=(entry["mtime_ns"], entry["mtime_ns"]))
        fsync_directory(target)
    fsync_directory(dest)
    fsync_directory(dest.parent)
    progress.report(force=True)
    return {"mode": "receive", "status": manifest["status"], "run_id": run_id,
            "dest": str(dest), "manifest": str(root / MARKER),
            "file_count": len(files), "total_bytes": progress.total,
            "independent_disk_verification": False}


def verify(dest, run_id):
    dest = checked_directory(dest)
    root = checked_directory(dest / run_id)
    with open_regular(root / MARKER) as source:
        manifest = json.load(source)
    if (manifest.get("schema_version") != 1 or manifest.get("kind") != "staging_copy"
            or manifest.get("run_id") != run_id
            or manifest.get("status") != "stream_received_pending_independent_verification"):
        raise ReceiverError("unexpected staging manifest")
    expected = {}
    for entry in manifest["files"]:
        parts = safe_parts(run_id + "/" + entry["path"], run_id)
        relative = "/".join(parts[1:])
        if relative in expected or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
            raise ReceiverError("invalid or duplicate manifest file: %s" % relative)
        expected[relative] = entry
    expected_dirs = set()
    for entry in manifest["directories"]:
        relative = entry["path"]
        if relative != ".":
            safe_parts(run_id + "/" + relative, run_id, True)
        if relative in expected_dirs:
            raise ReceiverError("duplicate manifest directory: %s" % relative)
        expected_dirs.add(relative)
    actual_files, actual_dirs = set(), set()
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current = checked_directory(current)
        actual_dirs.add(current.relative_to(root).as_posix())
        for name in dirnames:
            checked_directory(current / name)
        for name in filenames:
            candidate = current / name
            relative = candidate.relative_to(root).as_posix()
            info = candidate.lstat()
            if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise ReceiverError("unexpected special file: %s" % relative)
            if relative != MARKER:
                actual_files.add(relative)
    if actual_files != set(expected) or actual_dirs != expected_dirs:
        raise ReceiverError("destination inventory differs from staging manifest")
    progress = Progress("verify", run_id)
    for relative, entry in sorted(expected.items()):
        digest = hashlib.sha256()
        with open_regular(root.joinpath(*relative.split("/"))) as source:
            before = os.fstat(source.fileno())
            if before.st_size != entry["size"] or before.st_mtime_ns != entry["mtime_ns"]:
                raise ReceiverError("size or mtime mismatch: %s" % relative)
            while True:
                block = source.read(CHUNK)
                if not block:
                    break
                digest.update(block)
                progress.total += len(block)
                progress.report(relative)
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise ReceiverError("file changed during verification: %s" % relative)
        if digest.hexdigest() != entry["sha256"]:
            raise ReceiverError("SHA256 mismatch: %s" % relative)
        progress.files += 1
    if len(expected) != manifest["file_count"] or progress.total != manifest["total_bytes"]:
        raise ReceiverError("manifest totals mismatch")
    progress.report(force=True)
    return {"mode": "verify", "status": "disk_reread_verified", "run_id": run_id,
            "dest": str(dest), "file_count": progress.files, "total_bytes": progress.total,
            "source_inventory_comparison_required": True, "promoted": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", required=True, help="exclusive incoming directory, or existing incoming directory with --verify")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--verify", action="store_true", help="independently reread existing files; do not write anything")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.run_id) or args.run_id in (".", ".."):
        parser.error("run-id must be one safe directory name")
    try:
        result = verify(args.dest, args.run_id) if args.verify else receive(args.dest, args.run_id, sys.stdin.buffer)
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError, ReceiverError) as exc:
        emit({"event": "error", "mode": "verify" if args.verify else "receive",
              "run_id": args.run_id, "error": str(exc), "partial_destination_retained": not args.verify})
        return 1
    emit(result, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
