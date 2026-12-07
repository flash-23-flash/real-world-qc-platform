"""Preserve QC provenance across a fully verified, byte-identical raw relocation.

The optional administrator-owned manifest must be produced only AFTER a complete
SHA256 comparison. It is NOT a transfer queue and must never contain unverified
or partially copied sessions. Originals need not exist after cutover.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re

ENV = "VLN_VERIFIED_RELOCATIONS"
RESERVED_SOURCE_PREFIX = ".oss-verified-cleanup-"


class ReservedSourcePath(ValueError):
    pass


def is_reserved_source(path):
    return any(part.startswith(RESERVED_SOURCE_PREFIX) for part in Path(path).parts)


def reject_reserved_source(path):
    if is_reserved_source(path):
        raise ReservedSourcePath("reserved verified-cleanup path is not a recording source")



def _absolute(value):
    path = Path(value)
    reject_reserved_source(path)
    # This is an administrator-owned verification ledger, not a directory
    # traversal. Resolving every path on every manifest generation performs
    # thousands of CPFS/OSS metadata RPCs. Check canonical syntax here;
    # actual selected-source accesses still resolve/confine/stat/hash below.
    if (not path.is_absolute() or ".." in path.parts
            or str(path) != os.fspath(value) or os.path.normpath(value) != os.fspath(value)):
        raise ValueError("relocation paths must be canonical absolute paths")
    return path


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("relocation needs a complete SHA256")
    return value


@lru_cache(maxsize=4)
def _load(path, mtime_ns, size):
    manifest = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if manifest.get("version") != 1:
        raise ValueError("unknown verified relocation schema")
    result, origins = {}, set()
    for row in manifest.get("sessions", []):
        if row.get("verified") is not True:
            raise ValueError("unverified source relocation")
        old, new = _absolute(row["source_path"]), _absolute(row["destination_path"])
        if old == new or old.name != new.name:
            raise ValueError("relocation must preserve session ID")
        if str(new) in result or str(old) in origins:
            raise ValueError("duplicate relocation source or destination")
        origins.add(str(old))
        files, all_files = {}, {}
        seen = set()
        source_ref = row["source_ref"]
        expected_ref = PurePosixPath("raw", *new.parts[-3:]).as_posix()
        if source_ref != expected_ref or old.parts[-3:] != new.parts[-3:]:
            raise ValueError("relocation must preserve robot/date/session source reference")
        if not row.get("verified_at"):
            raise ValueError("relocation has no verification timestamp")
        for value in row["files"]:
            relative = PurePosixPath(value["relative_path"])
            if (relative.is_absolute() or relative.as_posix() != value["relative_path"]
                    or any(x in {".", ".."} for x in relative.parts)
                    or "\\" in value["relative_path"]):
                raise ValueError("relocation file path is not canonical")
            if value["relative_path"] in seen:
                raise ValueError("duplicate relocation file path")
            seen.add(value["relative_path"])
            for key in ("bytes", "source_mtime_ns", "destination_mtime_ns"):
                if type(value.get(key)) is not int or value[key] < 0:
                    raise ValueError("invalid relocation file size or timestamp")
            _sha(value["sha256"])
            all_files[value["relative_path"]] = value
            if relative.parts[:2] == ("raw", "bag") and len(relative.parts) == 3 and relative.suffix == ".mcap":
                files[value["relative_path"]] = value
        if not files:
            raise ValueError("relocated session has no verified MCAP files")
        result[str(new)] = {"source": old, "target": new, "files": files, "all_files": all_files,
                            "episode_sha256": _sha(row["episode_sha256"])}
    if origins.intersection(result):
        raise ValueError("chained relocations need a flattened verification manifest")
    return result


def entries():
    selected = os.environ.get(ENV)
    if not selected:
        return {}
    path = _absolute(selected)
    stat = path.stat()
    # Fail closed if configured manifest is absent or invalid.
    return _load(str(path), stat.st_mtime_ns, stat.st_size)


def relocation(session):
    return entries().get(str(Path(session).resolve()))


def has_verified_destination(session):
    # Discovery candidates already come from canonical, configured absolute
    # roots. This lookup only decides to skip an unused standby copy; actual
    # selected sources still receive the full resolved confinement checks.
    return str(Path(session)) in entries()


def _member(path, session):
    path, session = Path(path).resolve(), Path(session).resolve()
    if path == session or not path.is_relative_to(session):
        raise ValueError("source path escapes relocated recording")
    return path, session, path.relative_to(session).as_posix()


def file_identity(path, session):
    path, session, relative = _member(path, session)
    stat = path.stat()
    mtime_ns = stat.st_mtime_ns
    entry = relocation(session)
    if entry:
        verified = entry["files"].get(relative)
        if verified is None:
            raise ValueError("new/unverified MCAP in relocated source; rescan required")
        if (stat.st_size, stat.st_mtime_ns) != (verified["bytes"], verified["destination_mtime_ns"]):
            raise ValueError("relocated source changed since SHA256 verification")
        mtime_ns = verified["source_mtime_ns"]
    return {"path": relative, "size": stat.st_size, "mtime_ns": mtime_ns}


@lru_cache(maxsize=4096)
def _checked_metadata(path, size, mtime_ns, expected_sha256):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("relocated metadata changed: SHA256 no longer matches verified original")
    return raw


def _metadata_bytes(path, expected_sha256):
    stat = Path(path).stat()
    return _checked_metadata(str(path), stat.st_size, stat.st_mtime_ns, expected_sha256)


def catalog_read_json(path, session):
    """Display-only metadata reads avoid HEAD/GET for absent verified sidecars."""
    path, session = Path(path), Path(session)
    entry = relocation(session)
    if entry:
        relative = path.relative_to(session).as_posix()
        if relative == "episode.json":
            raw = _metadata_bytes(path, entry["episode_sha256"])
        elif relative not in entry["all_files"]:
            return {}
        else:
            raw = _metadata_bytes(path, entry["all_files"][relative]["sha256"])
        try:
            value = json.loads(raw.decode("utf-8-sig"))
            return value if isinstance(value, dict) else {}
        except ValueError:
            return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def catalog_file_exists(path, session):
    path, session = Path(path), Path(session)
    entry = relocation(session)
    if not entry:
        return path.is_file()
    try:
        relative = path.relative_to(session)
        if ".." in relative.parts:
            return False
        return relative.as_posix() in entry["all_files"]
    except ValueError:
        return False


def catalog_source_files(session):
    """Catalog checks preserve identity without rereading verified MCAP ranges.

    Playback Timeline/source_files and conversion verify_source still perform
    their original closed-bag and full-byte checks. Only a manifest with complete
    independent SHA256 verification enables this display-only optimization.
    """
    session = Path(session).resolve()
    entry = validate_session(session)
    if entry:
        return [session/path for path in sorted(entry["files"])]
    from timeline_index import source_files
    return source_files(session)


def validate_session(session):
    session = Path(session).resolve()
    entry = relocation(session)
    if not entry:
        return None
    _metadata_bytes(session / "episode.json", entry["episode_sha256"])
    paths = sorted((session / "raw" / "bag").glob("*.mcap"))
    found = {file_identity(path, session)["path"] for path in paths}
    if found != set(entry["files"]):
        raise ValueError("relocated MCAP set changed since SHA256 verification")
    return entry


def historical_session(session):
    """Only validated relocations may retain their old SQLite cache key."""
    session = Path(session).resolve()
    entry = validate_session(session)
    return entry["source"] if entry else session


def index_source_path(indexed_path, session):
    """Resolve an old absolute SQLite file path into a verified destination."""
    session = Path(session).resolve()
    indexed = Path(indexed_path).resolve()
    if indexed != session and indexed.is_relative_to(session):
        return indexed
    entry = relocation(session)
    if entry and indexed != entry["source"] and indexed.is_relative_to(entry["source"]):
        relative = indexed.relative_to(entry["source"])
        if relative.as_posix() not in entry["files"]:
            raise ValueError("index contains unverified relocated file")
        resolved = (session / relative).resolve()
        _member(resolved, session)
        return resolved
    raise ValueError("index file path is not inside the selected recording")


def choose_verified_duplicate(first, second):
    """Duplicate roots are allowed only for one exact verified old/new pair."""
    first, second = Path(first).resolve(), Path(second).resolve()
    for target, old in ((first, second), (second, first)):
        entry = relocation(target)
        if entry and entry["source"] == old:
            validate_session(target)
            try:
                # Refuse to hide a newly modified original under its verified
                # copy. Only disappearance of the WHOLE original directory
                # is the authorized post-cutover case, never partial damage.
                _metadata_bytes(old / "episode.json", entry["episode_sha256"])
                original_files = sorted((old / "raw" / "bag").glob("*.mcap"))
                if {p.relative_to(old).as_posix() for p in original_files} != set(entry["files"]):
                    if not old.exists():
                        validate_session(target)
                        return target
                    raise ValueError("original MCAP set changed after relocation")
                for path in original_files:
                    value = entry["files"][path.relative_to(old).as_posix()]
                    stat = path.stat()
                    if (stat.st_size, stat.st_mtime_ns) != (value["bytes"], value["source_mtime_ns"]):
                        raise ValueError("original MCAP changed after relocation")
            except FileNotFoundError:
                if old.exists():
                    raise
                # Atomic rename of an already verified original may race with
                # an in-progress catalog walk. Recheck the destination first.
                validate_session(target)
            return target
    raise ValueError("duplicate source is not an explicitly verified relocation")


def verify_content_digest(path, session, digest):
    """Worker full-byte verification remains authoritative after relocation."""
    _, session, relative = _member(path, session)
    entry = relocation(session)
    if entry:
        verified = entry["files"].get(relative)
        if verified is None or digest != verified["sha256"]:
            raise ValueError("relocated MCAP SHA256 no longer matches verified original")
