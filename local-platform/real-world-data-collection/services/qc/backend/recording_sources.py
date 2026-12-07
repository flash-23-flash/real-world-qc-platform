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
from verified_relocations import choose_verified_duplicate, historical_session, relocation, has_verified_destination
from oss_session_discovery import candidate_directories
from verified_relocations import is_reserved_source, reject_reserved_source, ReservedSourcePath


def _inside(path, root):
    reject_reserved_source(path)
    value, base = Path(path).resolve(), Path(root).resolve()
    reject_reserved_source(value)
    if value == base or not value.is_relative_to(base):
        raise ValueError("source path must be strictly inside its configured root")
    return value


def _overlap(first, second):
    return first == second or first.is_relative_to(second) or second.is_relative_to(first)


class RecordingSources:
    def __init__(self, root, config_path=None):
        self.root = Path(root).resolve()
        self.mounts = {}
        self.fallback_roots = set()
        self.oss_discovery = None
        self.unavailable = {}
        selected = config_path if config_path is not None else os.environ.get("VLN_RECORDING_SOURCES_CONFIG")
        if not selected:
            return
        config = json.loads(Path(selected).read_text(encoding="utf-8-sig"))
        if config.get("schema") != "vln-recording-sources/1":
            raise ValueError("unknown recording source configuration schema")
        configured_root = Path(config.get("legacy_root", ""))
        if not configured_root.is_absolute() or configured_root.resolve() != self.root:
            raise ValueError("recording source configuration belongs to another legacy root")
        unavailable = config.get("unavailable_sessions", [])
        if not isinstance(unavailable, list) or len(unavailable)>64:
            raise ValueError("invalid unavailable recording configuration")
        for item in unavailable:
            sid=item.get("id") if isinstance(item,dict) else None
            if not isinstance(sid,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}",sid):
                raise ValueError("invalid unavailable recording ID")
            reject_reserved_source(sid)
            self.unavailable[sid]=item
        self.oss_discovery = config.get("oss_discovery")
        mounts = config.get("mounts")
        if not isinstance(mounts, list) or len(mounts) > 64:
            raise ValueError("recording source mounts must be a bounded list")
        for item in mounts:
            robot = item.get("robot") if isinstance(item, dict) else None
            if not isinstance(robot, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", robot):
                raise ValueError("invalid robot source mount")
            path, cache = Path(item.get("path", "")), Path(item.get("cache_root", ""))
            if not path.is_absolute() or not cache.is_absolute():
                raise ValueError("mounted source and cache roots must be absolute")
            path, cache = path.resolve(), cache.resolve()
            if path.name != robot or path.parent.name != "raw":
                raise ValueError("mount must point at the named raw/<robot> directory")
            if _overlap(path, self.root) or _overlap(cache, self.root) or _overlap(path, cache):
                raise ValueError("mounted sources and caches must be separate from legacy raw data")
            for existing, existing_cache in self._all_mounts():
                if _overlap(path, existing) or _overlap(path, existing_cache) or _overlap(cache, existing):
                    raise ValueError("mounted source roots must not overlap other sources or caches")
            self.mounts.setdefault(robot, []).append((path, cache))
            if item.get("fallback_only") is True:
                self.fallback_roots.add(path)

    def _choose_duplicate(self, first, second):
        first, second = Path(first).resolve(), Path(second).resolve()
        for target, original in ((first, second), (second, first)):
            entry = relocation(target)
            if entry and entry["source"] == original:
                return choose_verified_duplicate(first, second)
        # Explicit standby roots do not override an existing unverified original.
        # Conflicts between ordinary roots, or between two standby roots, remain errors.
        first_fallback = any(first.is_relative_to(root) for root in self.fallback_roots)
        second_fallback = any(second.is_relative_to(root) for root in self.fallback_roots)
        if first_fallback != second_fallback:
            return second if first_fallback else first
        return choose_verified_duplicate(first, second)

    def _all_mounts(self):
        return tuple(pair for mounts in self.mounts.values() for pair in mounts)

    @property
    def source_roots(self):
        return (self.root, *(item[0] for item in self._all_mounts()))

    @property
    def cache_roots(self):
        return tuple(dict.fromkeys(item[1] for item in self._all_mounts()))

    def require_separate(self, path):
        candidate = Path(path).resolve()
        if any(_overlap(candidate, protected) for protected in (*self.source_roots, *self.cache_roots)):
            raise ValueError("writable sidecar/output directory overlaps a recording source or mounted cache")

    def sessions(self):
        found, refs, found_refs = {}, set(), {}

        def add(episode, base):
            try:
                session = _inside(episode.parent, base)
                _inside(episode, session)  # A metadata symlink cannot escape either.
            except ReservedSourcePath:
                return
            ref = self.reference(session)
            if session.name in found:
                existing = found[session.name]
                if self.reference(existing) != ref:
                    raise ValueError("duplicate run ID across different source references")
                found[session.name] = self._choose_duplicate(existing, session)
                return
            if ref in refs:
                raise ValueError("duplicate source reference across configured roots")
            found[session.name] = session
            found_refs[session.name] = ref
            refs.add(ref)

        raw = self.root / "raw" if (self.root / "raw").is_dir() else self.root
        for directory in raw.glob("*/*/*"):
            if directory.name in self.unavailable or is_reserved_source(directory):continue
            episode=directory/"episode.json"
            if episode.is_file():add(episode, self.root)
        for base, _ in self._all_mounts():
            directories = candidate_directories(base, self.oss_discovery) if base in self.fallback_roots else None
            for directory in (directories if directories is not None else base.glob("*/*")):
                if directory.name in self.unavailable or is_reserved_source(directory):continue
                existing = found.get(directory.name)
                if (base in self.fallback_roots and existing is not None
                        and not any(existing.is_relative_to(root) for root in self.fallback_roots)
                        and found_refs[directory.name] == f"raw/{base.name}/{directory.relative_to(base).as_posix()}"
                        and not has_verified_destination(directory)):
                    # This copy is explicitly in standby. Avoid an OSS HEAD for
                    # every known original while byte verification is pending.
                    continue
                episode=directory/"episode.json"
                if episode.is_file():add(episode, base)
        return found

    def locate(self, sid):
        """Resolve one recording without blocking on full-catalog discovery.

        The same duplicate-reference policy as sessions() applies to all
        matching candidates. OSS inventory/registry are listing hints only;
        metadata membership, live resolve and Timeline identity checks remain.
        """
        reject_reserved_source(sid)
        if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", sid):
            raise ValueError("invalid recording ID")
        if sid in self.unavailable:
            raise ValueError("recording metadata temporarily unavailable: " + str(self.unavailable[sid].get("reason", "storage error")))
        found, reference = None, None

        def add(directory, base):
            nonlocal found, reference
            episode = directory / "episode.json"
            if not episode.is_file():
                return
            session = _inside(directory, base)
            _inside(episode, session)
            ref = self.reference(session)
            if reference is not None and reference != ref:
                raise ValueError("duplicate run ID across different source references")
            found = session if found is None else self._choose_duplicate(found, session)
            reference = ref

        raw = self.root / "raw" if (self.root / "raw").is_dir() else self.root
        for directory in raw.glob("*/*/" + sid):
            add(directory, self.root)
        for base, _ in self._all_mounts():
            hints = candidate_directories(base, self.oss_discovery) if base in self.fallback_roots else None
            directories = (p for p in hints if p.name == sid) if hints is not None else base.glob("*/" + sid)
            for directory in directories:
                if (base in self.fallback_roots and found is not None
                        and not any(found.is_relative_to(root) for root in self.fallback_roots)
                        and reference == f"raw/{base.name}/{directory.relative_to(base).as_posix()}"
                        and not has_verified_destination(directory)):
                    continue
                add(directory, base)
        return self.resolve(reference, sid) if found is not None else None

    def reference(self, session):
        reject_reserved_source(session)
        session = Path(session).resolve()
        reject_reserved_source(session)
        if session != self.root and session.is_relative_to(self.root):
            return session.relative_to(self.root).as_posix()
        for robot, mounts in self.mounts.items():
            for base, _ in mounts:
                if session != base and session.is_relative_to(base):
                    relative = session.relative_to(base)
                    if len(relative.parts) != 2:
                        raise ValueError("mounted recording must be exactly <date>/<run>")
                    return f"raw/{robot}/{relative.as_posix()}"
        raise ValueError("recording is not in any configured source root")

    def resolve(self, reference, sid):
        reject_reserved_source(sid)
        if sid in self.unavailable:
            raise ValueError("recording metadata temporarily unavailable: " + str(self.unavailable[sid].get("reason", "storage error")))
        if not isinstance(reference, str) or not reference or any(c in reference for c in ("\\", "\0", ":")):
            raise ValueError("invalid source reference")
        relative = PurePosixPath(reference)
        reject_reserved_source(reference)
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
            for base, _ in self.mounts[relative.parts[1]]:
                candidate = base.joinpath(*relative.parts[2:])
                if base in self.fallback_roots and not has_verified_destination(candidate):
                    if any(not any(p.is_relative_to(root) for root in self.fallback_roots) for p in candidates):
                        continue
                    known = candidate_directories(base, self.oss_discovery)
                    if known is not None and candidate not in known:
                        continue
                mounted = _inside(candidate, base)
                if (mounted / "episode.json").is_file():
                    _inside(mounted / "episode.json", mounted)
                    candidates.append(mounted)
        if len(candidates) > 1:
            chosen = candidates[0]
            for duplicate in candidates[1:]:
                chosen = self._choose_duplicate(chosen, duplicate)
            candidates = [chosen]
        if not candidates:
            raise ValueError("recording is unavailable in configured source roots")
        return candidates[0]

    def cache_for(self, session, default):
        session = Path(session).resolve()
        # Validate membership and depth before selecting a writable cache.
        self.reference(session)
        original = historical_session(session)
        if original != session:
            if original.is_relative_to(self.root):
                return Path(default).resolve()
            for base, cache in self._all_mounts():
                if original.is_relative_to(base):
                    return cache
        for base, cache in self._all_mounts():
            if session.is_relative_to(base):
                return cache
        return Path(default).resolve()
