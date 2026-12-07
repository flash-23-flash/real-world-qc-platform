#!/usr/bin/env python3
"""Resume bounded MinIO chunks, verify raw files, then publish without overwrite.

No source objects are changed or deleted. Credentials are read only at startup,
never copied into metadata or logs. Only computed keys below --prefix are read.
"""

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import contextlib
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
import uuid

BUCKET = "vln-test"
CHUNK_SIZE = 64 * 1024 * 1024
BUFFER_SIZE = 4 * 1024 * 1024
JSON_LIMIT = 8 * 1024 * 1024
COPY_MARKER = "MIGRATION_COPY.json"
VERIFIED_MARKER = "MIGRATION_VERIFIED.json"
ALLOWED_RUN_IDS = frozenset(("realworld_run_20260922_105214_8aa9e716",
                             "rec_20260922_110742_1575c94d",
                             "rec_20260922_114527_79abaee5"))


class MigrationError(Exception):
    pass


def emit(value, stream=sys.stderr):
    print(json.dumps(value, sort_keys=True, ensure_ascii=True), file=stream, flush=True)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")


def checked_directory(path):
    path = Path(os.path.abspath(os.fspath(path)))
    for parent in reversed([path] + list(path.parents)):
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise MigrationError("unsafe directory ancestor: %s" % parent)
    return path


def mkdir_checked(path):
    checked_directory(path.parent)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    return checked_directory(path)


def safe_relative(value):
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise MigrationError("invalid relative file path")
    parts = value.split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        raise MigrationError("unsafe relative file path")
    if parts[0] in (COPY_MARKER, VERIFIED_MARKER):
        raise MigrationError("source collides with migration metadata")
    return parts


def regular_open(path, flags=os.O_RDONLY, mode=0o600):
    checked_directory(path.parent)
    try:
        before = path.lstat()
    except FileNotFoundError:
        before = None
    if before is not None and (not stat.S_ISREG(before.st_mode)
            or stat.S_ISLNK(before.st_mode) or before.st_nlink != 1
            or getattr(before, "st_file_attributes", 0) & 0x400):
        raise MigrationError("unsafe file: %s" % path)
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), mode)
    after = os.fstat(fd)
    if (not stat.S_ISREG(after.st_mode) or after.st_nlink != 1
            or (before is not None and (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino))):
        os.close(fd)
        raise MigrationError("file changed while opening: %s" % path)
    return fd


def fsync_directory(path):
    if os.name == "posix":
        checked_directory(path)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def read_local_json(path):
    with os.fdopen(regular_open(path), "rb") as stream:
        raw = stream.read(JSON_LIMIT + 1)
    if len(raw) > JSON_LIMIT:
        raise MigrationError("local JSON exceeds size limit")
    return json.loads(raw)


def save_json(path, value, replace=False):
    checked_directory(path.parent)
    if path.exists() or path.is_symlink():
        existing = read_local_json(path)
        if existing == value:
            return
        if not replace:
            raise MigrationError("existing migration metadata differs: %s" % path.name)
    temp = path.with_name(path.name + ".tmp_" + uuid.uuid4().hex)
    with os.fdopen(regular_open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as stream:
        stream.write(canonical(value) + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    if replace:
        # This path is restricted to this transfer's private checkpoint directory.
        if path.exists() or path.is_symlink():
            read_local_json(path)
        os.replace(temp, path)
    else:
        # An exclusive hard link avoids even an empty-file overwrite race.
        os.link(temp, path)
        os.unlink(temp)
    fsync_directory(path.parent)


@contextlib.contextmanager
def transfer_lock(path):
    fd = regular_open(path, os.O_RDWR | os.O_CREAT)
    try:
        if os.name == "posix":
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        yield
    finally:
        os.close(fd)


class State:
    def __init__(self, args):
        self.args = args
        self.start = self.last = time.monotonic()
        self.deadline = self.start + args.max_wait_seconds
        self.downloaded = self.completed = self.reused = self.verified = 0
        self.lock = threading.Lock()
        self.stopped = threading.Event()

    def check_time(self):
        if self.stopped.is_set():
            raise MigrationError("download stopped after failure; staging retained for resume")
        if time.monotonic() >= self.deadline:
            self.stopped.set()
            raise MigrationError("maximum transfer wait exceeded; staging retained for resume")

    def add(self, **counts):
        with self.lock:
            for key, amount in counts.items():
                setattr(self, key, getattr(self, key) + amount)

    def progress(self, phase, path=None, force=False):
        self.check_time()
        now = time.monotonic()
        with self.lock:
            if force or now - self.last >= 5:
                emit({"event": "progress", "run_id": self.args.run_id, "phase": phase,
                      "path": path, "downloaded_bytes": self.downloaded,
                      "completed_bytes": self.completed, "reused_bytes": self.reused,
                      "download_workers": getattr(self.args, "download_workers", 1),
                      "verified_bytes": self.verified, "elapsed_seconds": round(now - self.start, 3)})
                self.last = now

    def pause(self):
        self.progress("waiting")
        self.stopped.wait(min(self.args.poll, max(0, self.deadline - time.monotonic())))
        self.check_time()


@contextlib.contextmanager
def object_stream(client, key):
    response = client.get_object(BUCKET, key)
    try:
        yield response
    finally:
        response.close()
        response.release_conn()


def remote_json(client, key):
    try:
        with object_stream(client, key) as response:
            raw = response.read(JSON_LIMIT + 1)
    except Exception as exc:
        if getattr(exc, "code", None) in ("NoSuchKey", "NoSuchObject"):
            return None
        raise
    if len(raw) > JSON_LIMIT:
        raise MigrationError("remote JSON exceeds size limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise MigrationError("remote JSON must be an object")
    return value


def wait_json(client, key, state):
    while True:
        state.check_time()
        value = remote_json(client, key)
        if value is not None:
            return value
        state.pause()


def validate_inventory(inventory, run_id):
    if inventory.get("schema_version", inventory.get("schema")) != 1 or inventory.get("run_id") != run_id:
        raise MigrationError("source inventory schema or run ID mismatch")
    if inventory.get("robot_id", "ex001_robot7") != "ex001_robot7" or inventory.get("date", "2026-09-22") != "2026-09-22":
        raise MigrationError("source inventory robot/date differs from authorized destination")
    if inventory.get("chunk_size", CHUNK_SIZE) not in (8 * 1024 * 1024, 16 * 1024 * 1024, CHUNK_SIZE):
        raise MigrationError("chunk size must be 8, 16, or 64 MiB")
    files = inventory.get("files")
    if not isinstance(files, list) or not files or len(files) > 10000:
        raise MigrationError("invalid inventory file count")
    paths, total = set(), 0
    for entry in files:
        if not isinstance(entry, dict):
            raise MigrationError("invalid inventory file")
        safe_relative(entry.get("path"))
        if entry["path"] in paths:
            raise MigrationError("duplicate inventory path")
        paths.add(entry["path"])
        if (type(entry.get("size")) is not int or entry["size"] < 0
                or type(entry.get("mtime_ns")) is not int
                or not isinstance(entry.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", entry["sha256"])):
            raise MigrationError("invalid inventory size, mtime, or SHA256")
        total += entry["size"]
    declared = inventory.get("total_bytes", inventory.get("sizebytes"))
    if type(declared) is not int or total != declared:
        raise MigrationError("inventory total byte count mismatch")
    for path in paths:
        parts = path.split("/")
        if any("/".join(parts[:i]) in paths for i in range(1, len(parts))):
            raise MigrationError("inventory file/directory collision")
    return files, total


def validate_descriptor(value, key, file_index, chunk_index, offset, size):
    expected = {"key": key, "file_index": file_index, "chunk_index": chunk_index,
                "offset": offset, "size": size}
    for field, wanted in expected.items():
        if value.get(field) != wanted or type(value.get(field)) is not type(wanted):
            raise MigrationError("chunk descriptor mismatch: " + field)
    if not isinstance(value.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", value["sha256"]):
        raise MigrationError("invalid chunk SHA256")
    return {**expected, "sha256": value["sha256"]}


def chunk_hash(stream, offset, size, state):
    stream.seek(offset)
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        state.check_time()
        block = stream.read(min(BUFFER_SIZE, remaining))
        if not block:
            return None
        digest.update(block)
        remaining -= len(block)
        state.progress("checking_checkpoint")
    return digest.hexdigest()


def receive_chunk(client, descriptor, stream, state, path):
    stream.seek(descriptor["offset"])
    digest, remaining = hashlib.sha256(), descriptor["size"]
    with object_stream(client, descriptor["key"]) as response:
        while remaining:
            state.check_time()
            block = response.read(min(BUFFER_SIZE, remaining))
            if not block:
                raise MigrationError("chunk object is shorter than its descriptor")
            stream.write(block)
            digest.update(block)
            remaining -= len(block)
            state.add(downloaded=len(block))
            state.progress("receiving", path)
        if response.read(1):
            raise MigrationError("chunk object is longer than its descriptor")
    if digest.hexdigest() != descriptor["sha256"]:
        raise MigrationError("chunk SHA256 mismatch")
    stream.flush()
    os.fsync(stream.fileno())


def process_chunk(client, descriptor, target, receipt, state, path):
    """Each task owns a descriptor and file offset; it never truncates the file."""
    try:
        state.check_time()
        with os.fdopen(regular_open(target, os.O_RDWR), "r+b") as stream:
            reused = False
            if receipt.exists() or receipt.is_symlink():
                if read_local_json(receipt) != descriptor:
                    raise MigrationError("checkpoint differs from immutable descriptor")
                reused = chunk_hash(stream, descriptor["offset"], descriptor["size"], state) == descriptor["sha256"]
            if reused:
                state.add(reused=descriptor["size"])
            else:
                receive_chunk(client, descriptor, stream, state, path)
                state.check_time()  # No checkpoint after a timeout or peer failure.
                save_json(receipt, descriptor)
            state.add(completed=descriptor["size"])
    except BaseException:
        state.stopped.set()
        raise


def receive_file_chunks(client, args, file_index, entry, chunk_size, target, receipts, state):
    workers = getattr(args, "download_workers", 1)
    pending = set()
    # At most `workers` futures exist; the whole recording is never queued.
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="cpfs-chunk") as pool:
        try:
            for chunk_index, offset in enumerate(range(0, entry["size"], chunk_size)):
                if len(pending) >= workers:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        future.result()
                state.check_time()
                key = args.prefix + "chunks/%05d/%07d" % (file_index, chunk_index)
                size = min(chunk_size, entry["size"] - offset)
                descriptor = validate_descriptor(wait_json(client, key + ".json", state), key, file_index, chunk_index, offset, size)
                receipt = receipts / ("%05d_%07d.receipt" % (file_index, chunk_index))
                pending.add(pool.submit(process_chunk, client, descriptor, target, receipt, state, entry["path"]))
            for future in pending:
                future.result()
        except BaseException:
            state.stopped.set()
            for future in pending:
                future.cancel()
            raise
    # Exiting the executor joins every task before mtime restoration or verify.


def reread_files(root, files, state):
    expected = {entry["path"] for entry in files}
    actual = set()
    for current, dirs, names in os.walk(root, followlinks=False):
        current = checked_directory(current)
        for name in dirs:
            checked_directory(current / name)
        for name in names:
            candidate = current / name
            fd = regular_open(candidate)
            os.close(fd)
            relative = candidate.relative_to(root).as_posix()
            if relative not in (COPY_MARKER, VERIFIED_MARKER):
                actual.add(relative)
    if actual != expected:
        raise MigrationError("staging file inventory differs from source")
    for entry in files:
        digest = hashlib.sha256()
        with os.fdopen(regular_open(root.joinpath(*safe_relative(entry["path"]))), "rb") as stream:
            before = os.fstat(stream.fileno())
            if before.st_size != entry["size"] or before.st_mtime_ns != entry["mtime_ns"]:
                raise MigrationError("staging size or mtime differs from source")
            while True:
                state.check_time()
                block = stream.read(BUFFER_SIZE)
                if not block:
                    break
                digest.update(block)
                state.add(verified=len(block))
                state.progress("independent_disk_verification", entry["path"])
            after = os.fstat(stream.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise MigrationError("staging file changed during verification")
        if digest.hexdigest() != entry["sha256"]:
            raise MigrationError("full-file SHA256 differs from source")


def publish_hardlinks(source, destination):
    """CPFS fallback: exclusive directory, payload first, verified marker last."""
    os.mkdir(destination, 0o700)
    directories, payloads = [Path(".")], []
    for current, dirs, names in os.walk(source, followlinks=False):
        current = checked_directory(current)
        relative = current.relative_to(source)
        for name in dirs:
            checked_directory(current / name)
            child = relative / name
            checked_directory((destination / child).parent)
            os.mkdir(destination / child, 0o700)
            directories.append(child)
        for name in names:
            child = relative / name
            if child.as_posix() != VERIFIED_MARKER:
                payloads.append(child)
    if not (source / VERIFIED_MARKER).exists():
        raise MigrationError("verified staging marker missing before publication")
    for child in payloads:
        fd = regular_open(source / child)
        try:
            os.link(source / child, destination / child, follow_symlinks=False)
        finally:
            os.close(fd)
    for child in reversed(directories):
        fsync_directory(destination / child)
    fd = regular_open(source / VERIFIED_MARKER)
    try:
        os.link(source / VERIFIED_MARKER, destination / VERIFIED_MARKER, follow_symlinks=False)
    finally:
        os.close(fd)
    fsync_directory(destination)
    fsync_directory(destination.parent)
    # The final directory is now complete and durable. Remove only our known
    # staging hardlinks; a cleanup failure must not hide successful publication.
    cleanup_remaining = []
    for child in payloads + [Path(VERIFIED_MARKER)]:
        try:
            checked_directory((source / child).parent)
            a, b = (source / child).lstat(), (destination / child).lstat()
            if (not stat.S_ISREG(a.st_mode) or not stat.S_ISREG(b.st_mode)
                    or (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino)):
                raise MigrationError("staging link changed after publication")
            os.unlink(source / child)
        except (OSError, MigrationError):
            cleanup_remaining.append(child.as_posix())
    for child in reversed(directories):
        try:
            checked_directory(source / child)
            os.rmdir(source / child)
        except (OSError, MigrationError):
            pass
    return {"method": "exclusive_directory_hardlinks", "staging_cleanup_remaining": cleanup_remaining}


def publish_noreplace(source, destination):
    checked_directory(source)
    checked_directory(destination.parent)
    if os.name == "nt":
        os.rename(source, destination)  # Windows rename refuses existing targets.
        return {"method": "exclusive_rename", "staging_cleanup_remaining": []}
    libc = ctypes.CDLL(None, use_errno=True)
    function = getattr(libc, "renameat2", None)
    if function is None:
        return publish_hardlinks(source, destination)
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
        code = ctypes.get_errno()
        if code in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            return publish_hardlinks(source, destination)
        raise OSError(code, os.strerror(code))
    return {"method": "exclusive_rename", "staging_cleanup_remaining": []}


def receive(client, args):
    if args.run_id not in ALLOWED_RUN_IDS:
        raise MigrationError("run ID is outside the three explicitly authorized completed recordings")
    if getattr(args, "download_workers", 1) not in (1, 2):
        raise MigrationError("download workers must be 1 or 2")
    args.prefix = args.prefix.rstrip("/") + "/"
    prefix_pattern = r"vln-recordings/migration-rescue/(20260922_[A-Za-z0-9_-]+)/" + re.escape(args.run_id) + r"/"
    match = re.fullmatch(prefix_pattern, args.prefix)
    if not match:
        raise MigrationError("prefix is outside the authorized migration namespace")
    root = checked_directory(args.cpfs_root)
    stage = mkdir_checked(root / (".migration_incoming_" + match.group(1)))
    state = State(args)
    with transfer_lock(stage / (".lock_" + args.run_id)):
        incoming = mkdir_checked(stage / args.run_id)
        receipts = mkdir_checked(stage / (".receipts_" + args.run_id))
        final_parent = root
        for part in ("raw", "ex001_robot7", "2026-09-22"):
            final_parent = mkdir_checked(final_parent / part)
        final = final_parent / args.run_id
        if final.exists() or final.is_symlink():
            raise MigrationError("final destination already exists; refusing overwrite")
        inventory = wait_json(client, args.prefix + "source_inventory.json", state)
        files, total = validate_inventory(inventory, args.run_id)
        chunk_size = inventory.get("chunk_size", CHUNK_SIZE)
        identity = {"prefix": args.prefix, "bucket": BUCKET, "source_inventory": inventory}
        save_json(stage / (".source_inventory_" + args.run_id + ".json"), identity)
        state.progress("starting", force=True)
        for file_index, entry in enumerate(files):
            parts = safe_relative(entry["path"])
            parent = incoming
            for part in parts[:-1]:
                parent = mkdir_checked(parent / part)
            target = parent / parts[-1]
            with os.fdopen(regular_open(target, os.O_RDWR | os.O_CREAT), "r+b") as stream:
                if os.fstat(stream.fileno()).st_size > entry["size"]:
                    raise MigrationError("staged file is larger than source")
                stream.truncate(entry["size"])
                receive_file_chunks(client, args, file_index, entry, chunk_size, target, receipts, state)
                stream.flush()
                os.utime(target, ns=(entry["mtime_ns"], entry["mtime_ns"]))
                os.fsync(stream.fileno())
            fsync_directory(parent)
        complete = wait_json(client, args.prefix + "TRANSFER_COMPLETE.json", state)
        if complete.get("source_inventory", complete) != inventory:
            raise MigrationError("TRANSFER_COMPLETE inventory differs from initial source inventory")
        # A fresh disk pass is mandatory even when every chunk checkpoint existed.
        reread_files(incoming, files, state)
        inventory_digest = hashlib.sha256(canonical(inventory)).hexdigest()
        copy = {"schema_version": 1, "kind": "staging_copy", "method": "minio_chunks",
                "status": "received_and_verified", "run_id": args.run_id,
                "prefix": args.prefix, "source_inventory_sha256": inventory_digest,
                "files": files, "file_count": len(files), "total_bytes": total}
        verified = {"schema_version": 1, "kind": "migration_disk_verification",
                    "status": "verified", "run_id": args.run_id,
                    "source_inventory_sha256": inventory_digest,
                    "file_count": len(files), "total_bytes": total,
                    "scope": "raw_copy_only", "producer_ready": False,
                    "source_inventory": inventory, "destination": str(final),
                    "source_deleted": False, "playback_ready": False}
        save_json(incoming / COPY_MARKER, copy)
        save_json(incoming / VERIFIED_MARKER, verified)
        fsync_directory(incoming)
        state.check_time()
        publication = publish_noreplace(incoming, final)
        fsync_directory(final_parent)
        fsync_directory(stage)
        return {"status": "published_verified_raw_copy", "run_id": args.run_id,
                "destination": str(final), "file_count": len(files), "total_bytes": total,
                "downloaded_bytes": state.downloaded, "reused_bytes": state.reused,
                "verified_bytes": state.verified, "source_deleted": False,
                "download_workers": getattr(args, "download_workers", 1),
                "publication": publication}


def make_client(credentials_path, timeout, download_workers=1):
    from minio import Minio
    import urllib3
    credentials = read_local_json(Path(credentials_path))
    endpoint = credentials.get("MINIO_ENDPOINT", "PRIVATE_NETWORK_HOST:9000")
    secure = str(credentials.get("MINIO_SECURE", "0")).lower() in ("1", "true")
    endpoint = re.sub(r"^https?://", "", endpoint).rstrip("/")
    http = urllib3.PoolManager(maxsize=download_workers + 1, block=True,
                               timeout=urllib3.Timeout(connect=min(10, timeout), read=timeout),
                               retries=urllib3.Retry(total=2, backoff_factor=0.3))
    return Minio(endpoint, access_key=credentials["MINIO_ACCESS_KEY"],
                 secret_key=credentials["MINIO_SECRET_KEY"], secure=secure,
                 region=credentials.get("MINIO_REGION", "us-east-1"), http_client=http)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--cpfs-root", required=True)
    parser.add_argument("--credentials", default="/opt/vln-data/USERS/flash/vln-pipeline/credentials.json")
    parser.add_argument("--poll", type=float, default=2)
    parser.add_argument("--max-wait-seconds", type=float, default=21600)
    parser.add_argument("--request-timeout", type=float, default=60)
    parser.add_argument("--download-workers", type=int, choices=(1, 2), default=1)
    args = parser.parse_args(argv)
    if not 0 < args.poll <= 60 or args.max_wait_seconds <= 0 or not 0 < args.request_timeout <= 300:
        parser.error("poll must be (0,60], max wait positive, request timeout (0,300]")
    try:
        result = receive(make_client(args.credentials, args.request_timeout, args.download_workers), args)
    except Exception as exc:
        # SDK exceptions can include signed request information. Never log those.
        detail = str(exc) if isinstance(exc, MigrationError) else type(exc).__name__
        emit({"event": "error", "run_id": args.run_id, "error": detail,
              "staging_retained": True, "source_deleted": False})
        return 1
    emit(result, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
