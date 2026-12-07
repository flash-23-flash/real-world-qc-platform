"""Closed-session and no-follow file guards for the raw-first return contract."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import sqlite3
from contextlib import closing

from pipeline_common import read_json
from sync_cpfs_session import safe_relative

CONTRACT = 'vln-raw-first-1'
MCAP_MAGIC = b'\x89MCAP0\r\n'


def real_session(session: Path, output: Path):
    output = Path(output).absolute()
    session = Path(session).absolute()
    relative = session.relative_to(output)
    if len(relative.parts) != 3 or session == output:
        raise ValueError('expected exact robot/date/run recording directory')
    for path in (output, output / relative.parts[0], session.parent, session):
        if path.is_symlink() or not path.is_dir() or path.resolve() != path:
            raise ValueError('symlinked or absent recording directory')
    safe_relative(relative.as_posix())
    return session, relative


def closed_session(session: Path, output: Path):
    session, relative = real_session(session, output)
    for name in ('episode.json', 'LOCAL_READY'):
        if (session / name).is_symlink():
            raise ValueError('symlinked session boundary')
    ready = read_json(session / 'LOCAL_READY', {})
    episode = read_json(session / 'episode.json', {})
    if ready.get('return_contract') != CONTRACT:
        raise ValueError('legacy recording is not enrolled for automatic reclamation')
    if (episode.get('episode_id') != relative.name or episode.get('robot_id') != relative.parts[0]
            or episode.get('recording_status') != 'completed' or not episode.get('ended_at')):
        raise ValueError('recording is active, incomplete, or has mismatched identity')
    if ready.get('episode_id', relative.name) != relative.name:
        raise ValueError('closed recording boundary identity mismatch')
    return episode


def source_stat(value):
    return {'dev': value.st_dev, 'ino': value.st_ino, 'mtime_ns': value.st_mtime_ns,
            'size': value.st_size}


def checked_path(session: Path, relative: str):
    parts = safe_relative(relative).parts
    path = session
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError('symlink in payload path')
    path.resolve().relative_to(session.resolve())
    return path


def file_identity(path: Path):
    value = path.lstat()
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise ValueError('payload is not a unique regular file')
    return source_stat(value)


def hash_checked_file(session: Path, relative: str, expected=None, progress=None):
    path = checked_path(session, relative)
    before = file_identity(path)
    if expected is not None and before != expected:
        raise ValueError('payload file identity changed')
    result = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        if source_stat(os.fstat(fd)) != before:
            raise ValueError('payload changed while opening')
        while True:
            block = os.read(fd, 2 * 1024 * 1024)
            if not block:
                break
            result.update(block)
            if progress:
                progress(len(block))
        if source_stat(os.fstat(fd)) != before or file_identity(path) != before:
            raise ValueError('payload changed while hashing')
    finally:
        os.close(fd)
    return before, result.hexdigest()


def payload_files(session: Path):
    """Only immutable dataset content; reject unknown/symlinked raw payloads."""
    for name in ('episode.json', 'events.jsonl', 'recording_command.json', 'recorder.log'):
        path = session / name
        if path.is_symlink():
            raise ValueError('symlink in metadata')
        if path.exists():
            file_identity(path)
            yield path, name
    for directory in ('raw', 'derived'):
        base = session / directory
        if base.is_symlink():
            raise ValueError('symlinked payload root')
        if not base.exists():
            continue
        if not base.is_dir():
            raise ValueError('payload root is not a directory')
        for parent, directories, files in os.walk(base, followlinks=False):
            for name in directories:
                path = Path(parent) / name
                if path.is_symlink():
                    raise ValueError('symlinked payload directory')
            for name in sorted(files):
                path = Path(parent) / name
                file_identity(path)
                relative = path.relative_to(session).as_posix()
                safe_relative(relative)
                # Do not silently drop unfinished files from the safety manifest.
                if name.startswith('.') or path.suffix in ('.tmp', '.part', '.active'):
                    raise ValueError('unfinished payload file')
                yield path, relative


def check_mcap_boundaries(session: Path, rows):
    # The producer already validates rosbag metadata. Recheck immutable storage
    # boundaries without importing ROS or generating any robot-side derivative.
    storage = read_json(session / 'LOCAL_READY', {}).get('storage_id', 'mcap')
    if storage not in ('mcap', 'sqlite3'):
        raise ValueError('unsupported closed bag storage')
    suffix = '.mcap' if storage == 'mcap' else '.db3'
    bags = [row for row in rows if row['path'].startswith('raw/bag/') and row['path'].endswith(suffix)]
    if not bags or not any(row['path'] == 'raw/bag/metadata.yaml' for row in rows):
        raise ValueError('closed bag payload and metadata.yaml are required')
    if storage == 'sqlite3' and any(row['path'].endswith(('-wal', '-shm', '-journal')) for row in rows):
        raise ValueError('SQLite sidecar journal remains; close/checkpoint bag before return')
    for row in bags:
        path = checked_path(session, row['path'])
        if path.stat().st_size < 16:
            raise ValueError('truncated bag')
        if storage == 'sqlite3':
            with path.open('rb') as stream:
                if stream.read(16) != b'SQLite format 3\x00':
                    raise ValueError('SQLite bag header mismatch')
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as database:
                if database.execute('PRAGMA quick_check').fetchone() != ('ok',):
                    raise ValueError('SQLite bag integrity failure')
                tables = {entry[0] for entry in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {'messages', 'topics'}.issubset(tables):
                    raise ValueError('SQLite payload is not a ROS bag')
            continue
        with path.open('rb') as stream:
            first = stream.read(8)
            stream.seek(-8, os.SEEK_END)
            last = stream.read(8)
        if first != MCAP_MAGIC or last != MCAP_MAGIC:
            raise ValueError('MCAP close marker is missing')


def unlink_exact_file(session: Path, relative: str, expected):
    """Unlink through no-follow directory FDs; never remove a computed tree."""
    if os.name != 'posix':
        raise RuntimeError('robot cleanup requires POSIX no-follow dirfd support')
    parts = safe_relative(relative).parts
    if parts[0] not in ('raw', 'derived') or len(parts) < 2:
        raise ValueError('cleanup path is outside the data payload whitelist')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(session, flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        value = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1 or source_stat(value) != expected:
            raise ValueError('payload identity changed immediately before unlink')
        os.unlink(parts[-1], dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)
