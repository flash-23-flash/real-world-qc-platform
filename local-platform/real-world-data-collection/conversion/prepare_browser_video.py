#!/usr/bin/env python3
"""Create a browser-compatible, average-timing-corrected copy; keep source intact.

Requires imageio-ffmpeg in an isolated Python environment. Timing evidence must
match this episode and decoded frame count. Does not edit the upload manifest.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--timing-json", type=Path, required=True)
    args = parser.parse_args()
    import imageio_ffmpeg

    session = args.session.resolve()
    evidence = json.loads(args.timing_json.read_text(encoding="utf-8"))
    episode = json.loads((session / "episode.json").read_text(encoding="utf-8"))
    if evidence["episode_id"] != episode["episode_id"] or evidence["robot_id"] != episode["robot_id"]:
        raise ValueError("timing evidence belongs to a different episode/robot")
    fps = float(evidence["average_fps"])
    if not math.isfinite(fps) or not 0 < fps <= 240 or evidence["nonpositive_deltas"] != 0:
        raise ValueError("invalid or nonmonotonic timing evidence")
    expected_count = int(evidence["frame_count"])
    span = (int(evidence["last_timestamp_ns"]) - int(evidence["first_timestamp_ns"])) / 1e9
    if expected_count < 2 or span <= 0 or not math.isclose(fps, (expected_count - 1) / span, rel_tol=1e-8):
        raise ValueError("timing evidence FPS/count/span mismatch")
    source = session / "derived/head_rgb.mp4"
    target = session / "derived/head_rgb_web.mp4"
    sidecar = session / "derived/playback.json"
    if target.exists() or sidecar.exists():
        raise FileExistsError("playback copy or sidecar already exists; refusing overwrite")
    source_hash = sha256(source)
    manifest = json.loads((session / "manifest.json").read_text(encoding="utf-8"))
    entry = next(row for row in manifest["files"] if row["path"] == "derived/head_rgb.mp4")
    if source_hash != entry["sha256"] or source.stat().st_size != entry["bytes"]:
        raise ValueError("source differs from uploaded manifest")
    frames, _ = imageio_ffmpeg.count_frames_and_secs(str(source))
    if frames != expected_count:
        raise ValueError(f"decoded source frames {frames} != timing frames {expected_count}")
    reader = imageio_ffmpeg.read_frames(str(source))
    metadata = next(reader)
    reader.close()
    original_fps = float(metadata["fps"])
    original_duration = frames / original_fps
    part = target.with_name(f"head_rgb_web.{os.getpid()}.part.mp4")
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-n", "-i", str(source),
        "-map", "0:v:0", "-an", "-vf", f"setpts=N/({fps:.12f}*TB)",
        "-r", f"{fps:.12f}", "-fps_mode", "cfr", "-c:v", "libx264",
        "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", "-threads", "2", str(part),
    ]
    subprocess.run(command, check=True)
    out_frames, _ = imageio_ffmpeg.count_frames_and_secs(str(part))
    if out_frames != frames:
        raise ValueError(f"transcode changed frame count: {frames} -> {out_frames}")
    reader = imageio_ffmpeg.read_frames(str(part))
    out_metadata = next(reader)
    reader.close()
    expected_duration = frames / fps
    if abs(float(out_metadata["duration"]) - expected_duration) > 0.15 or "h264" not in out_metadata["codec"]:
        raise ValueError(f"unexpected output metadata: {out_metadata}")
    if sha256(source) != source_hash:
        raise ValueError("source changed during transcode")
    video = {
        "path": "derived/head_rgb_web.mp4", "label": "头部 RGB · 正常时长",
        "codec": "h264", "fps": fps, "duration_s": expected_duration,
        "frame_count": frames, "source_path": "derived/head_rgb.mp4",
        "source_duration_s": original_duration, "source_fps": original_fps,
        "speed_factor": fps / original_fps, "timing_source": evidence["source"],
        "capture_span_s": span, "bytes": part.stat().st_size,
        "sha256": sha256(part), "source_sha256": source_hash,
        "note": "按采集时间戳平均帧率校正；保留全部帧和原视频，不是逐帧可变帧率精确重建。",
    }
    info = {"schema_version": "vln-playback-0.1", "created_at": datetime.now(timezone.utc).isoformat(),
            "episode_id": episode["episode_id"], "videos": [video], "timing_evidence": evidence}
    # Exclusively create final paths; do not replace another worker's output.
    # A missing sidecar means the frontend will not advertise this copy yet.
    with part.open("rb") as src, target.open("xb") as dst:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            dst.write(block)
        dst.flush()
        os.fsync(dst.fileno())
    if sha256(target) != video["sha256"]:
        raise ValueError("final playback copy failed hash verification")
    with sidecar.open("x", encoding="utf-8") as stream:
        json.dump(info, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    part.unlink()  # Only this process's redundant verified temporary copy.
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
