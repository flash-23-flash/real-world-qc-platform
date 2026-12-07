#!/usr/bin/env python3
"""CPFS-side browser copies; original MinIO files and manifest remain immutable."""
from __future__ import annotations

import argparse
import math
import os
from pathlib import Path
import subprocess

from pipeline_common import atomic_json, now, read_json, sha256
from sync_cpfs_session import safe_relative


def contained(session, name):
    path = session / safe_relative(name).as_posix()
    path.resolve().relative_to(session.resolve())
    if path.is_symlink():
        raise ValueError('symlink rejected')
    return path


def copy_valid(session, row, verify_hash=False):
    """Fast polls compare size/mtime; repair attempts verify the stored digest."""
    try:
        target = contained(session, row['path'])
        stat = target.stat()
        if not target.is_file() or stat.st_size != row['bytes']:
            return False
        if verify_hash:
            return sha256(target) == row['sha256']
        return stat.st_mtime_ns == row.get('mtime_ns')
    except (OSError, ValueError, KeyError, TypeError):
        return False


def playback_files_ready(session: Path):
    """Check ready browser copies without hashing every large video each poll."""
    try:
        descriptor = contained(session, 'derived/multimodal.json')
        source = read_json(descriptor)
        playback = read_json(contained(session, 'derived/playback.json'))
        if not isinstance(source, dict) or not isinstance(playback, dict):
            return False
        if playback.get('status') != 'ready' or playback.get('source_multimodal_sha256') != sha256(descriptor):
            return False
        source_paths = [row['path'] for row in source['videos']]
        copies = playback['videos']
        if len(copies) != len(source_paths) or {row.get('source_path') for row in copies} != set(source_paths):
            return False
        return all(copy_valid(session, row) for row in copies)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def prepare(session: Path):
    session = session.resolve()
    if not (session / 'CPFS_READY').is_file():
        raise ValueError('CPFS verification required before preparing playback')
    descriptor = contained(session, 'derived/multimodal.json')
    source_info = read_json(descriptor)
    if source_info is None:
        return {'state': 'legacy', 'note': 'No multimodal descriptor; existing playback preserved'}
    if not isinstance(source_info, dict) or source_info.get('schema_version') != 'vln-multimodal-0.1' or not isinstance(source_info.get('videos'), list):
        raise ValueError('invalid multimodal source descriptor')
    sidecar = contained(session, 'derived/playback.json')
    try:
        previous = read_json(sidecar)
    except ValueError:
        previous = None  # A generated, interrupted sidecar can be rebuilt.
    manifest = read_json(session / 'manifest.json')
    records = {row['path']: row for row in manifest['files']}
    if 'derived/playback.json' in records:
        raise ValueError('browser sidecar would overwrite an archive payload')
    descriptor_entry = records['derived/multimodal.json']
    descriptor_hash = sha256(descriptor)
    if descriptor.stat().st_size != descriptor_entry['bytes'] or descriptor_hash != descriptor_entry['sha256']:
        raise ValueError('multimodal descriptor differs from synced manifest')
    existing = {}
    if isinstance(previous, dict) and previous.get('status') == 'ready':
        if previous.get('source_multimodal_sha256') != descriptor_hash:
            raise ValueError('existing playback belongs to different source')
        existing = {row.get('source_path'): row for row in previous.get('videos', []) if isinstance(row, dict)}
    # Verify every archived source before touching any generated browser copy.
    sources = []
    for row in source_info['videos']:
        source = contained(session, row['path'])
        entry = records[row['path']]
        if source.stat().st_size != entry['bytes'] or sha256(source) != entry['sha256']:
            raise ValueError('video differs from synced manifest')
        fps = float(row['fps'])
        if not math.isfinite(fps) or not 0 < fps <= 240:
            raise ValueError('invalid video FPS')
        target = source.with_name(source.stem + '_web.mp4')
        target.relative_to(session / 'derived')
        target_name = target.relative_to(session).as_posix()
        target = contained(session, target_name)
        if target_name in records:
            raise ValueError('browser output would overwrite an archive payload')
        old = existing.get(row['path'])
        if old and old.get('path') != target_name:
            raise ValueError('existing browser output has unexpected path')
        reusable = old if old and copy_valid(session, old, verify_hash=True) else None
        sources.append((row, source, entry, fps, target, reusable))
    if isinstance(previous, dict) and previous.get('status') == 'ready' and len(previous.get('videos', [])) == len(sources) and all(item[-1] for item in sources):
        # Upgrade older metadata once; subsequent polls need only stat().
        previous['videos'] = [{**old, 'mtime_ns': target.stat().st_mtime_ns} for _, _, _, _, target, old in sources]
        atomic_json(sidecar, previous)
        return previous
    atomic_json(sidecar, {'schema_version': 'vln-playback-0.1', 'status': 'processing',
                         'episode_id': manifest['episode_id'], 'updated_at': now(), 'videos': [],
                         'source_multimodal_sha256': descriptor_hash})
    videos = []
    for row, source, entry, fps, target, reusable in sources:
        if reusable:
            videos.append({**reusable, 'mtime_ns': target.stat().st_mtime_ns})
            continue
        import imageio_ffmpeg
        # This deterministic output belongs to this preparation step only. A
        # crashed transcode is replaced only after a fresh temporary copy passes QC.
        part = target.with_name(target.stem + f'.{os.getpid()}.tmp.mp4')
        part = contained(session, part.relative_to(session).as_posix())
        if part.relative_to(session).as_posix() in records:
            raise ValueError('temporary browser output would overwrite an archive payload')
        command = [imageio_ffmpeg.get_ffmpeg_exe(), '-hide_banner', '-loglevel', 'error', '-y',
                   '-i', str(source), '-map', '0:v:0', '-an', '-vf', 'pad=ceil(iw/2)*2:ceil(ih/2)*2',
                   '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23', '-pix_fmt', 'yuv420p',
                   '-movflags', '+faststart', '-threads', '2', '-fps_mode', 'passthrough', str(part)]
        subprocess.run(command, check=True, timeout=3600)
        count, _ = imageio_ffmpeg.count_frames_and_secs(str(part))
        if count != int(row['frame_count']):
            raise ValueError('browser transcode changed frame count')
        reader = imageio_ffmpeg.read_frames(str(part))
        metadata = next(reader)
        reader.close()
        if 'h264' not in metadata['codec'] or abs(metadata['duration'] - count / fps) > max(.2, count / fps * .01):
            raise ValueError('browser video metadata verification failed')
        os.replace(part, target)
        videos.append({**row, 'path': target.relative_to(session).as_posix(), 'codec': 'h264',
                       'source_path': row['path'], 'source_sha256': entry['sha256'],
                       'source_fps': fps, 'source_duration_s': row.get('duration_s', count / fps),
                       'speed_factor': 1.0, 'bytes': target.stat().st_size, 'sha256': sha256(target),
                       'mtime_ns': target.stat().st_mtime_ns,
                       'note': 'Average acquisition-timestamp FPS; not variable-frame-rate reconstruction'})
    result = {'schema_version': 'vln-playback-0.1', 'created_at': now(), 'status': 'ready',
              'episode_id': manifest['episode_id'], 'videos': videos,
              'source_multimodal_sha256': descriptor_hash}
    atomic_json(sidecar, result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session', type=Path, required=True)
    args = parser.parse_args()
    print(prepare(args.session))
