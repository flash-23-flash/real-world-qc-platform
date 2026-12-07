"""Local listing hints for OSS sessions; never a content-verification bypass.

The inventory is a complete successful OSS API listing from the migration audit.
The return daemon separately records each newly completed episode atomically.
If either existing file is malformed, fall back to ordinary filesystem discovery.
"""
from functools import lru_cache
import json
from pathlib import Path, PurePosixPath
from verified_relocations import is_reserved_source


@lru_cache(maxsize=8)
def _read(path, mtime_ns, size):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _load(path):
    path = Path(path)
    stat = path.stat()
    return _read(str(path), stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=8)
def _groups(path, mtime_ns, size, mount_root, registry):
    """Group once per local file revision, rather than once per robot mount."""
    value = _read(path, mtime_ns, size)
    mount = Path(mount_root)
    groups = {}
    if registry:
        if value.get("version") != 1 or not isinstance(value.get("sessions"), list):
            raise ValueError("invalid completed-session registry")
        candidates = []
        for item in value["sessions"]:
            candidate = Path(item["destination_path"])
            if not candidate.is_absolute() or ".." in candidate.parts:
                raise ValueError("invalid completed-session path")
            candidates.append(candidate)
    else:
        if not isinstance(value.get("objects"), dict) or not value.get("at"):
            raise ValueError("invalid OSS inventory")
        candidates = []
        for key in value["objects"]:
            # Other objects do not participate in discovery or filesystem reads.
            if not key.endswith("/episode.json"):
                continue
            relative = PurePosixPath(key)
            if (relative.is_absolute() or relative.as_posix() != key
                    or any(p in {".", ".."} for p in relative.parts) or "\\" in key):
                raise ValueError("invalid OSS inventory key")
            candidates.append(mount.joinpath(*relative.parts[:-1]))
    for candidate in candidates:
        if is_reserved_source(candidate):
            continue
        if not candidate.is_relative_to(mount):
            raise ValueError("discovered session escapes OSS mount")
        groups.setdefault(str(candidate.parent.parent), set()).add(candidate)
    return groups


def _grouped_file(path, mount, *, registry=False):
    path = Path(path)
    stat = path.stat()
    return _groups(str(path), stat.st_mtime_ns, stat.st_size, str(mount), registry)


def candidate_directories(base, config):
    """Return listing hints, or None to require the original filesystem walk."""
    if not config:
        return None
    try:
        mount = Path(config["mount_root"])
        if not mount.is_absolute() or not base.is_relative_to(mount):
            return None
        groups = _grouped_file(config["inventory"], mount)
        discovered = set(groups.get(str(base), ()))
        registry_path = config.get("completed")
        if registry_path and Path(registry_path).exists():
            groups = _grouped_file(registry_path, mount, registry=True)
            discovered.update(groups.get(str(base), ()))
        # An absent robot in the initial inventory may be new or omitted. Keep
        # the filesystem fallback, so incomplete hints cannot hide that root.
        return sorted(discovered) if discovered else None
    except (OSError, ValueError, TypeError, KeyError):
        return None
