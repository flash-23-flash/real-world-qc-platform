#!/usr/bin/env python3
"""Compare raw TF and agentic-vln joint-corrected head-camera extrinsics."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
import rosbag2_py
from rclpy.serialization import deserialize_message
from rosidl_runtime_py.utilities import get_message

import offline_local_target_filter as common


def nearest_head_joints(dataset: Path, stamp: float) -> tuple[float, dict[str, float]]:
    reader = rosbag2_py.SequentialReader()
    reader.open(
        rosbag2_py.StorageOptions(uri=str(dataset / "rosbag"), storage_id="mcap"),
        rosbag2_py.ConverterOptions("cdr", "cdr"),
    )
    types = {row.name: row.type for row in reader.get_all_topics_and_types()}
    topics = [name for name in ("/head/joint_states", "/joint_states") if name in types]
    if not topics:
        raise ValueError("bag has no head joint-state topic")
    message_types = {name: get_message(types[name]) for name in topics}
    best = None
    while reader.has_next():
        topic, serialized, bag_stamp_ns = reader.read_next()
        if topic not in message_types:
            continue
        message = deserialize_message(serialized, message_types[topic])
        header_stamp = common.stamp_seconds(message.header.stamp)
        item_stamp = header_stamp if header_stamp > 0 else bag_stamp_ns * 1e-9
        positions = {str(name): float(value) for name, value in zip(message.name, message.position)}
        if not {"head_pitch_joint", "head_yaw_joint"} & positions.keys():
            continue
        candidate = (abs(item_stamp - stamp), item_stamp, positions)
        if best is None or candidate[0] < best[0]:
            best = candidate
    if best is None:
        raise ValueError("head_pitch_joint/head_yaw_joint absent from recorded joint states")
    return best[1], best[2]


def agentic_joint_extrinsic(origin: np.ndarray, pitch: float, yaw: float) -> np.ndarray:
    """base_link<-camera optical, matching agentic-vln build_joint_optical_transform."""
    cp, sp = math.cos(pitch), math.sin(pitch)
    cy, sy = math.cos(yaw), math.sin(yaw)
    matrix = np.eye(4, dtype=np.float64)
    matrix[:3, :3] = np.asarray(
        [[sy, cy * sp, cy * cp], [-cy, sy * sp, sy * cp], [0.0, -cp, -sp]],
        dtype=np.float64,
    )
    matrix[:3, 3] = origin
    return matrix


def rotation_distance_deg(first: np.ndarray, second: np.ndarray) -> float:
    delta = first[:3, :3].T @ second[:3, :3]
    cosine = np.clip((np.trace(delta) - 1.0) * 0.5, -1.0, 1.0)
    return math.degrees(math.acos(float(cosine)))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset")
    parser.add_argument("--timestamp", type=float, default=1786968583.607397079)
    args = parser.parse_args()
    dataset = Path(args.dataset).expanduser().resolve()
    _series, tree, _range = common.read_bag(dataset)
    raw = tree.ancestor_from_child(
        "base_link", "camera_head_front_color_optical_frame", args.timestamp
    )
    joint_stamp, joints = nearest_head_joints(dataset, args.timestamp)
    pitch = float(joints.get("head_pitch_joint", 0.0))
    yaw = float(joints.get("head_yaw_joint", 0.0))
    corrected = agentic_joint_extrinsic(raw[:3, 3], pitch, yaw)
    report = {
        "timestamp": args.timestamp,
        "joint_timestamp": joint_stamp,
        "joint_skew_ms": abs(joint_stamp - args.timestamp) * 1000.0,
        "head_pitch_rad": pitch,
        "head_pitch_deg": math.degrees(pitch),
        "head_yaw_rad": yaw,
        "head_yaw_deg": math.degrees(yaw),
        "T_base_head_rgb_raw_tf": raw.tolist(),
        "T_base_head_rgb_agentic_joint_corrected": corrected.tolist(),
        "rotation_difference_deg": rotation_distance_deg(raw, corrected),
        "method": "TF translation + agentic-vln joint optical rotation",
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
