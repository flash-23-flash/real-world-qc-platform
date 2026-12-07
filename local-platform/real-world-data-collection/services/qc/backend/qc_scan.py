#!/usr/bin/env python3
"""Read-only integrity and multimodal QC scanner for a closed MCAP session."""
from __future__ import annotations

from datetime import datetime, timezone
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import statistics
import sqlite3
import time

from qc_timestamp_policy import timestamp_check, POLICY_VERSION, TF_REORDER_TOLERANCE_NS
from mcap.reader import make_reader
from verified_relocations import file_identity
from PIL import Image, ImageStat

from timeline_index import MAGIC, source_files, read_json, cache_path, Timeline, build_index


def _check(name, status, message, **extra):
    value = {"name": name, "status": status, "message": message}
    value.update(extra)
    return value


def _fingerprint(files, session):
    h = hashlib.sha256()
    for path in files:
        st = file_identity(path, session)
        h.update(f"{st['path']}\0{st['size']}\0{st['mtime_ns']}".encode())
    return h.hexdigest()


def _source_check(files):
    checks = []
    total = 0
    for path in files:
        size = path.stat().st_size
        total += size
        try:
            with path.open("rb") as stream:
                first = stream.read(8)
                stream.seek(-8, 2)
                last = stream.read(8)
            if first != MAGIC or last != MAGIC:
                checks.append(_check("mcap_boundary", "fail", f"{path.name} header/footer is incomplete"))
            else:
                checks.append(_check("mcap_boundary", "pass", f"{path.name} is closed", file=path.name, size_bytes=size))
        except (OSError, ValueError) as exc:
            checks.append(_check("mcap_boundary", "fail", f"{path.name}: {exc}"))
    return checks, total


def _summary(files):
    topics = {}
    messages = 0
    starts, ends = [], []
    errors = []
    for path in files:
        try:
            with path.open("rb") as stream:
                summary = make_reader(stream).get_summary()
            if not summary:
                raise ValueError("missing MCAP summary")
            stats = getattr(summary, "statistics", None)
            if stats:
                messages += int(getattr(stats, "message_count", 0) or 0)
                starts.append(getattr(stats, "message_start_time", None))
                ends.append(getattr(stats, "message_end_time", None))
            for channel in summary.channels.values():
                schema = summary.schemas.get(channel.schema_id)
                typ = schema.name if schema else "unknown"
                key = channel.topic
                row = topics.setdefault(key, {"topic": key, "type": typ, "message_count": 0, "files": []})
                row["files"].append(path.name)
            # Summary statistics are global. Per-topic counts are populated from
            # the local replay index when available; this avoids decoding payloads.
        except Exception as exc:
            errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
    return topics, messages, starts, ends, errors


def _qc_engine(session, cache):
    index = cache_path(cache, session)
    try:
        return Timeline(session, index)
    except (ValueError, sqlite3.Error) as exc:
        stale = not index.exists() or str(exc) in {
            "source identity changed; rebuild index", "index incomplete or incompatible"}
        if not stale:
            raise
        # Rebuild only the disposable cache of a closed bag. build_index uses
        # an exclusive lock and verifies source stability before atomic replace.
        build_index(session, cache, progress=lambda *args: None)
        return Timeline(session, index)


def _indexed_stats(session, cache):
    if not cache:
        return {}, []
    try:
        engine = _qc_engine(session, cache)
        info = engine.info()
        return {row["topic"]: dict(row) for row in info.get("topics", [])}, []
    except Exception as exc:
        return {}, [f"index unavailable: {type(exc).__name__}: {exc}"]


def _index_quality(session, cache, mode, indexed, profile=None):
    """Bounded timestamp and image decode checks using the read-only index."""
    checks, invalid_frames = [], 0
    if not indexed or not cache:
        return checks, invalid_frames
    try:
        engine = _qc_engine(session, cache)
        video_topics = []
        with closing(engine.db()) as db:
            for row in indexed.values():
                tid = row.get("id")
                if not tid:
                    continue
                total = int(db.execute("SELECT count(*) FROM messages WHERE topic_id=?", (tid,)).fetchone()[0])
                if not total:
                    continue
                # Inspect physical MCAP order with a bounded dynamic-TF allowance.
                # Never sort on timestamp: genuine clock regressions must stay visible.
                checks.append(timestamp_check(db, row, mode, total))
                if row.get("last_t") is not None and row.get("first_t") is not None and row.get("last_t") > row.get("first_t"):
                    row["rate_hz"] = round(float(row.get("message_count", total)) / (row["last_t"] - row["first_t"]), 3)
                if row.get("kind") in {"image", "depth"}:
                    from qc_video import codec_name, unpack_transport_image
                    first_row = db.execute("SELECT * FROM messages WHERE topic_id=? ORDER BY t_ns,id LIMIT 1", (tid,)).fetchone()
                    try:
                        first_msg, _ = engine._message(db, first_row)
                        fmt = str(getattr(first_msg, 'format', '')).lower()
                    except Exception as exc:
                        checks.append(_check('image_decode_topic', 'needs_review', str(exc), topic=row['topic']))
                        continue
                    try:
                        codec_name(fmt)
                        video_topics.append(row)
                        continue
                    except NotImplementedError:
                        if row['topic'].endswith(('/h26x', '/h264', '/h265')):
                            checks.append(_check('video_decode', 'needs_review', 'unknown H.26x format: '+fmt, topic=row['topic']))
                            continue
                    # Sample actual topic bounds; recording t=0 may precede its first message.
                    times = sorted(set([float(row['first_t']), (float(row['first_t'])+float(row['last_t']))/2, float(row['last_t'])]))
                    for cursor in times:
                        sample_id = None
                        try:
                            rr = db.execute("SELECT * FROM messages WHERE topic_id=? AND t_ns<=? ORDER BY t_ns DESC,id DESC LIMIT 1", (tid, engine.zero+round(cursor*1e9))).fetchone()
                            if rr is None:
                                raise ValueError('sample message unavailable')
                            sample_id = rr['id']
                            msg, _ = engine._message(db, rr)
                            if not len(msg.data):
                                raise ValueError('empty image payload (0 bytes)')
                            if str(getattr(msg, 'format', '')).lower() == 'zstd':
                                msg = unpack_transport_image(msg)
                            from timeline_index import image_preview
                            jpeg, payload = image_preview(msg, row['kind'])
                            image = Image.open(io.BytesIO(jpeg))
                            image.thumbnail((160, 120))
                            stat = ImageStat.Stat(image.convert('L'))
                            mean, spread = stat.mean[0], stat.stddev[0]
                            if spread < 1.0 and (mean <= 3.0 or mean >= 252.0):
                                raise ValueError('sampled image is uniformly black/white')
                            expected = (profile or {}).get('expected_resolution', {}).get(row['topic'])
                            if expected and [payload.get('width'), payload.get('height')] != list(expected):
                                raise ValueError('image resolution differs from configured expectation')
                        except (ImportError, NotImplementedError) as exc:
                            checks.append(_check('image_decode_sample', 'needs_review', str(exc), topic=row['topic'], t=cursor, sample_id=sample_id))
                        except Exception as exc:
                            invalid_frames += 1
                            checks.append(_check('image_decode_sample', 'fail', type(exc).__name__+': '+str(exc)[:300], topic=row['topic'], t=cursor, sample_id=sample_id))
        from qc_video import check_video_streams
        checks.extend(check_video_streams(engine, video_topics, (profile or {}).get('expected_resolution', {})))
        checks.append(_check("image_decode_samples", "fail" if invalid_frames else "pass",
                             f"{invalid_frames} invalid/undecodable/black-white sampled image frames"))
    except Exception as exc:
        checks.append(_check("timestamp_sequence", "needs_review", f"timestamp check unavailable: {exc}"))
    return checks, invalid_frames


def scan_session(session: Path, cache: Path | None = None, mode="sampled", profile=None, progress=None):
    """Return a JSON-serialisable report.  Never writes beneath *session*."""
    session = Path(session).resolve()
    started = datetime.now(timezone.utc).isoformat()
    checks, size_bytes = [], 0
    episode_hash = None
    try:
        episode_bytes = (session / "episode.json").read_bytes()
        episode_hash = hashlib.sha256(episode_bytes).hexdigest()
        episode = json.loads(episode_bytes.decode("utf-8-sig"))
        if not isinstance(episode, dict):
            raise ValueError("episode.json must contain an object")
        files = source_files(session)
        source_fingerprint = _fingerprint(files, session)
    except Exception as exc:
        return {"schema_version": "vln-qc-report/1", "mode": mode, "overall_status": "fail", "created_at": started,
                "source_episode_sha256": episode_hash,
                "checks": [_check("source_files", "fail", str(exc))], "flags": [str(exc)], "manual_checks": [], "topic_stats": {}}
    source_checks, size_bytes = _source_check(files)
    checks.extend(source_checks)
    if episode.get("recording_status") not in {None, "completed", "done", "stopped", "failed", "error"}:
        checks.append(_check("recording_closed", "fail", f"recording_status={episode.get('recording_status')}; stop recording before QC"))
    else:
        checks.append(_check("recording_closed", "pass", "recording is closed"))
    required = ("episode_id", "robot_id", "started_at")
    missing = [key for key in required if not episode.get(key)]
    checks.append(_check("metadata", "fail" if missing else "pass", "missing: " + ", ".join(missing) if missing else "episode metadata present", missing=missing))
    topics, total_messages, starts, ends, errors = _summary(files)
    indexed, index_errors = _indexed_stats(session, cache)
    for name, row in indexed.items():
        topics[name].update(row)
    if errors:
        checks.append(_check("mcap_summary", "fail", "; ".join(errors[:8])))
    else:
        checks.append(_check("mcap_summary", "pass", f"{len(topics)} topics discovered", topic_count=len(topics)))
    if index_errors:
        checks.append(_check("topic_index", "needs_review", "; ".join(index_errors)))
    else:
        checks.append(_check("topic_index", "pass", "replay index available", topic_count=len(topics)))
    quality_checks, invalid_frames = _index_quality(session, cache, mode, indexed, profile)
    checks.extend(quality_checks)
    for name, row in indexed.items():
        if name in topics:
            topics[name].update(row)
    expected_rates = (profile or {}).get("expected_rates_hz", {}) if isinstance(profile, dict) else {}
    if expected_rates:
        for topic, expected in expected_rates.items():
            actual = topics.get(topic, {}).get("rate_hz")
            if actual is None:
                checks.append(_check("frame_rate", "needs_review", f"{topic}: no measured rate", topic=topic, expected_hz=expected))
            else:
                try:
                    delta = abs(float(actual) - float(expected)) / max(float(expected), 1e-9)
                    checks.append(_check("frame_rate", "pass" if delta <= 0.10 else "fail", f"{topic}: {actual:.3f} Hz (expected {expected})", topic=topic, actual_hz=actual, expected_hz=expected))
                except (TypeError, ValueError, ZeroDivisionError):
                    checks.append(_check("frame_rate", "needs_review", f"{topic}: invalid baseline", topic=topic))
    if invalid_frames:
        checks.append(_check("invalid_frame_rate", "fail", f"{invalid_frames} sampled frames failed decode", invalid_frames=invalid_frames))
    duration = None
    if starts and ends and all(x is not None for x in starts + ends):
        duration = max(0.0, (max(ends) - min(starts)) / 1_000_000_000)
    elif indexed:
        duration = max(float(row.get("last_t", 0) or 0) for row in indexed.values())
    checks.append(_check("timestamp_range", "pass" if duration is not None else "needs_review",
                         f"duration {duration:.3f}s" if duration is not None else "timestamp range unavailable", duration_s=duration))
    expected_topics = profile.get("required_topics", []) if isinstance(profile, dict) else []
    missing_topics = [topic for topic in expected_topics if topic not in topics]
    if expected_topics:
        checks.append(_check("required_topics", "fail" if missing_topics else "pass",
                             "missing required topics: " + ", ".join(missing_topics[:20])
                             if missing_topics else "all required topics are present",
                             missing_topics=missing_topics))
    # These fields cannot be established from MCAP bytes alone and therefore
    # remain explicit manual gates rather than silently passing.
    manual = [
        {"name": "time_sync", "label": "跨模态时间同步（毫秒级）", "status": "needs_review", "message": "请在时间轴对齐双目/RGB-D/LiDAR/IMU后确认"},
        {"name": "semantic_alignment", "label": "轨迹与视觉语义对齐", "status": "needs_review", "message": "需人工检查轨迹是否与画面运动一致"},
        {"name": "collision_and_path", "label": "碰撞、停顿与最短路径", "status": "needs_review", "message": "通过回放及轨迹标注确认"},
    ]
    # A sampled run is deliberately preliminary. A full run can pass the
    # machine checks but still remains review-gated until the user approves it.
    try:
        metadata_stable = hashlib.sha256((session / "episode.json").read_bytes()).hexdigest() == episode_hash
        checks.append(_check("source_metadata_stable", "pass" if metadata_stable else "fail",
                             "episode metadata unchanged during scan" if metadata_stable else "episode metadata changed during scan; rescan required"))
    except OSError as exc:
        checks.append(_check("source_metadata_stable", "fail", f"episode metadata cannot be rechecked: {exc}"))
    try:
        files_stable = _fingerprint(source_files(session), session) == source_fingerprint
        checks.append(_check("source_files_stable", "pass" if files_stable else "fail",
                             "MCAP files unchanged during scan" if files_stable else "MCAP files changed during scan; rescan required"))
    except (OSError, ValueError) as exc:
        checks.append(_check("source_files_stable", "fail", f"MCAP files cannot be rechecked: {exc}"))
    hard_fail = any(x["status"] == "fail" for x in checks)
    overall = "fail" if hard_fail else "needs_review"
    flags = []
    if mode != "full":
        flags.append("快速检查仅抽样，发布前必须重新运行全量检查")
    if not indexed:
        flags.append("未找到本地时间轴索引，话题帧率/时间戳连续性需补充检查")
    if profile:
        if missing_topics:
            flags.append("缺少基准话题: " + ", ".join(missing_topics[:20]))
    return {
        "schema_version": "vln-qc-report/1", "session_id": session.name, "mode": mode,
        "created_at": started, "updated_at": datetime.now(timezone.utc).isoformat(),
        "overall_status": overall, "status": overall, "source_fingerprint": source_fingerprint,
        "source_episode_sha256": episode_hash,
        "size_bytes": size_bytes, "duration_s": duration, "message_count": total_messages,
        "checks": checks, "flags": flags, "manual_checks": manual,
        "topic_stats": sorted(topics.values(), key=lambda x: x.get("topic", "")),
        "timestamp_policy": {"version": POLICY_VERSION, "tf_reorder_tolerance_ms": TF_REORDER_TOLERANCE_NS / 1_000_000,
                             "comparison": "lateness_from_high_watermark", "scope": "dynamic_tf_only"},
        "profile": profile or {}, "raw_read_only": True,
    }


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("session", type=Path)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--mode", choices=("sampled", "full"), default="sampled")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = scan_session(args.session, args.cache, args.mode)
    text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
