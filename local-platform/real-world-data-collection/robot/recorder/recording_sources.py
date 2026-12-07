"""Explicit, read-only robot-root mounts without changing legacy source refs.

VLN_RECORDING_SOURCES_CONFIG names an administrator-owned JSON file. There is
no API to change mounts. Each mount exposes only raw/<robot>/<date>/<run> from
one trusted robot directory; raw MCAP, sidecars and caches are never moved.
"""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re


def _inside(path, root):
    value, base = Path(path).resolve(), Path(root).resolve()
    if value == base or not value.is_relative_to(base):
        raise ValueError("source path must be strictly inside its configured root")
    return value


def _overlap(first, second):
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


class RecordingSources:
    def __init__(self, root, config_path=None):
        self.root = Path(root).resolve()
        self.mounts = {}
        selected = config_path if config_path is not None else os.environ.get("VLN_RECORDING_SOURCES_CONFIG")
        if not selected:
            return
        config = json.loads(Path(selected).read_text(encoding="utf-8-sig"))
        if config.get("schema") != "vln-recording-sources/1":
            raise ValueError("unknown recording source configuration schema")
        configured_root = Path(config.get("legacy_root", ""))
        if not configured_root.is_absolute() or configured_root.resolve() != self.root:
            raise ValueError("recording source configuration belongs to another legacy root")
        mounts = config.get("mounts")
        if not isinstance(mounts, list) or len(mounts) > 16:
            raise ValueError("recording source mounts must be a bounded list")
        for item in mounts:
            robot = item.get("robot") if isinstance(item, dict) else None
            if not isinstance(robot, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", robot):
                raise ValueError("invalid robot source mount")
            if robot in self.mounts:
                raise ValueError("duplicate robot source mount")
            path, cache = Path(item.get("path", "")), Path(item.get("cache_root", ""))
            if not path.is_absolute() or not cache.is_absolute():
                raise ValueError("mounted source and cache roots must be absolute")
            path, cache = path.resolve(), cache.resolve()
            if path.name != robot or path.parent.name != "raw":
                raise ValueError("mount must point at the named raw/<robot> directory")
            if _overlap(path, self.root) or _overlap(cache, self.root) or _overlap(path, cache):
                raise ValueError("mounted sources and caches must be separate from legacy raw data")
            for existing, existing_cache in self.mounts.values():
                if _overlap(path, existing) or _overlap(path, existing_cache) or _overlap(cache, existing):
                    raise ValueError("mounted source roots must not overlap other sources or caches")
            self.mounts[robot] = (path, cache)

    @property
    def source_roots(self):
        return (self.root, *(item[0] for item in self.mounts.values()))

    @property
    def cache_roots(self):
        return tuple(dict.fromkeys(item[1] for item in self.mounts.values()))

    def require_separate(self, path):
        candidate = Path(path).resolve()
        if any(_overlap(candidate, protected) for protected in (*self.source_roots, *self.cache_roots)):
            raise ValueError("writable sidecar/output directory overlaps a recording source or mounted cache")

    def sessions(self):
        found, refs = {}, set()

        def add(episode, base):
            session = _inside(episode.parent, base)
            _inside(episode, session)  # A metadata symlink cannot escape either.
            ref = self.reference(session)
            if session.name in found or ref in refs:
                raise ValueError("duplicate run ID or source reference across configured roots")
            found[session.name] = session
            refs.add(ref)

        raw = self.root / "raw" if (self.root / "raw").is_dir() else self.root
        for episode in raw.glob("*/*/*/episode.json"):
            add(episode, self.root)
        for base, _ in self.mounts.values():
            for episode in base.glob("*/*/episode.json"):
                add(episode, base)
        return found

    def reference(self, session):
        session = Path(session).resolve()
        if session != self.root and session.is_relative_to(self.root):
            return session.relative_to(self.root).as_posix()
        for robot, (base, _) in self.mounts.items():
            if session != base and session.is_relative_to(base):
                relative = session.relative_to(base)
                if len(relative.parts) != 2:
                    raise ValueError("mounted recording must be exactly <date>/<run>")
                return f"raw/{robot}/{relative.as_posix()}"
        raise ValueError("recording is not in any configured source root")

    def resolve(self, reference, sid):
        if not isinstance(reference, str) or not reference or any(c in reference for c in ("\\", "\0", ":")):
            raise ValueError("invalid source reference")
        relative = PurePosixPath(reference)
        if relative.is_absolute() or str(relative) != reference or any(p in {".", ".."} for p in relative.parts):
            raise ValueError("source reference must be a canonical relative path")
        if relative.name != sid:
            raise ValueError("source reference has wrong session ID")
        candidates = []
        legacy = _inside(self.root.joinpath(*relative.parts), self.root)
        if (legacy / "episode.json").is_file():
            _inside(legacy / "episode.json", legacy)
            candidates.append(legacy)
        if len(relative.parts) == 4 and relative.parts[0] == "raw" and relative.parts[1] in self.mounts:
            base, _ = self.mounts[relative.parts[1]]
            mounted = _inside(base.joinpath(*relative.parts[2:]), base)
            if (mounted / "episode.json").is_file():
                _inside(mounted / "episode.json", mounted)
                candidates.append(mounted)
        if len(candidates) > 1:
            raise ValueError("duplicate source reference across configured roots")
        if not candidates:
            raise ValueError("recording is unavailable in configured source roots")
        return candidates[0]

    def cache_for(self, session, default):
        session = Path(session).resolve()
        # Validate membership and depth before selecting a writable cache.
        self.reference(session)
        for base, cache in self.mounts.values():
            if session.is_relative_to(base):
                return cache
        return Path(default).resolve()
