#!/usr/bin/env python3
"""Best-effort CPFS post-processing for one MCAP session.

It extracts RGB streams and odometry when ROS2 Python, cv2 and (for raw Image)
cv_bridge are available. Missing optional dependencies are recorded in qc.json
instead of making the raw session unusable.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from video_timing import infer_video_timing


HEAD_COMPRESSED = "/camera_head_front/color/image_raw/compressed"
HEAD_RAW = "/camera_head_front/color/image_raw"
CHASSIS_RAW = "/camera_chassis_front/color/image_raw"
ODOM = "/odom"


def stamp_ns(msg) -> int:
    try:
        return int(msg.header.stamp.sec) * 1_000_000_000 + int(msg.header.stamp.nanosec)
    except (AttributeError, TypeError, ValueError, OverflowError):
        # Keep decoded frames indexed; video timing can use the bag clock.
        return 0


def write_video(cv2, frames, output: Path, fps: float):
    if not frames:
        return 0
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError("video fps must be finite and positive")
    output.parent.mkdir(parents=True, exist_ok=True)
    height, width = frames[0].shape[:2]
    writer = cv2.VideoWriter(str(output), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
    try:
        if not writer.isOpened():
            raise RuntimeError(f"cannot open video writer for {output}")
        for frame in frames:
            if frame.shape[1] != width or frame.shape[0] != height:
                frame = cv2.resize(frame, (width, height))
            writer.write(frame)
    finally:
        writer.release()
    return len(frames)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--fallback-fps", type=float, default=15.0,
                        help="Used only when neither frame clock is usable; always recorded as a QC warning")
    args = parser.parse_args()
    if not math.isfinite(args.fallback_fps) or args.fallback_fps <= 0:
        parser.error("--fallback-fps must be finite and positive")
    session = args.session.resolve()
    bag = session / "raw" / "bag"
    derived = session / "derived"
    derived.mkdir(parents=True, exist_ok=True)
    qc = {"session": str(session), "status": "ok", "warnings": []}
    try:
        import cv2
        import numpy as np
        import rosbag2_py
        from rclpy.serialization import deserialize_message
        from rosidl_runtime_py.utilities import get_message
    except Exception as exc:
        qc["status"] = "skipped"
        qc["warnings"].append(f"missing ROS2/OpenCV dependency: {exc}")
        (derived / "qc.json").write_text(json.dumps(qc, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0

    try:
        reader = rosbag2_py.SequentialReader()
        reader.open(rosbag2_py.StorageOptions(uri=str(bag), storage_id="mcap"), rosbag2_py.ConverterOptions("", ""))
        topic_types = {x.name: x.type for x in reader.get_all_topics_and_types()}
    except Exception as exc:
        qc["status"] = "failed"
        qc["warnings"].append(f"cannot open MCAP: {exc}")
        (derived / "qc.json").write_text(json.dumps(qc, ensure_ascii=False, indent=2), encoding="utf-8")
        return 1

    cv_bridge = None
    try:
        from cv_bridge import CvBridge
        cv_bridge = CvBridge()
    except Exception:
        qc["warnings"].append("cv_bridge unavailable; raw sensor_msgs/Image streams are not converted")
    frame_files = {"head": 0, "chassis": 0}
    videos = {"head_compressed": [], "head_raw": [], "chassis": []}
    frame_records = {stream: [] for stream in videos}
    trajectory_path = derived / "trajectory.jsonl"
    frame_index_path = derived / "frames.jsonl"
    with trajectory_path.open("w", encoding="utf-8") as trajectory, frame_index_path.open("w", encoding="utf-8") as frame_index:
        while reader.has_next():
            topic, raw, bag_time_ns = reader.read_next()
            typ = topic_types.get(topic)
            if not typ:
                continue
            try:
                msg = deserialize_message(raw, get_message(typ))
            except Exception:
                continue
            if topic == ODOM:
                pose = msg.pose.pose
                twist = msg.twist.twist
                trajectory.write(json.dumps({"timestamp_ns": stamp_ns(msg), "bag_timestamp_ns": bag_time_ns, "x": pose.position.x, "y": pose.position.y, "z": pose.position.z, "qx": pose.orientation.x, "qy": pose.orientation.y, "qz": pose.orientation.z, "qw": pose.orientation.w, "vx": twist.linear.x, "vy": twist.linear.y, "wz": twist.angular.z}, ensure_ascii=False) + "\n")
                continue
            stream = "head_compressed" if topic == HEAD_COMPRESSED else "head_raw" if topic == HEAD_RAW else "chassis" if topic == CHASSIS_RAW else ""
            if not stream:
                continue
            image = None
            try:
                if topic == HEAD_COMPRESSED:
                    image = cv2.imdecode(np.frombuffer(bytes(msg.data), dtype=np.uint8), cv2.IMREAD_COLOR)
                elif cv_bridge is not None:
                    image = cv_bridge.imgmsg_to_cv2(msg, desired_encoding="bgr8")
            except Exception:
                image = None
            if image is None:
                continue
            idx = len(videos[stream])
            videos[stream].append(image)
            record = {"timestamp_ns": stamp_ns(msg), "bag_timestamp_ns": bag_time_ns,
                      "stream": stream, "frame_index": idx}
            frame_records[stream].append(record)
            frame_index.write(json.dumps(record, ensure_ascii=False) + "\n")

    qc["stream_timing"] = {}
    for stream, records in frame_records.items():
        if records:
            timing = infer_video_timing(records, fallback_fps=args.fallback_fps)
            qc["stream_timing"][stream] = timing
            qc["warnings"].extend(f"{stream}: {warning}" for warning in timing["warnings"])
    qc["video_timing"] = {}
    output_streams = {
        "head": "head_compressed" if videos["head_compressed"] else "head_raw",
        "chassis": "chassis",
    }
    for name, stream in output_streams.items():
        if not videos[stream]:
            continue
        timing = qc["stream_timing"][stream]
        output = derived / f"{name}_rgb.mp4"
        qc["video_timing"][name] = {**timing, "source_stream": stream,
                                    "path": output.relative_to(session).as_posix(), "written_frames": 0}
        try:
            frame_files[name] = write_video(cv2, videos[stream], output, fps=timing["fps"])
            qc["video_timing"][name]["written_frames"] = frame_files[name]
        except Exception as exc:
            qc["status"] = "failed"
            qc["warnings"].append(f"cannot encode {stream}: {exc}")
    qc["streams"] = frame_files
    qc["trajectory"] = str(trajectory_path.name)
    qc["frames"] = str(frame_index_path.name)
    (derived / "qc.json").write_text(json.dumps(qc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(qc, ensure_ascii=False, indent=2))
    return 1 if qc["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
