#!/usr/bin/env python3
"""Optional tool: summarize a run_motion_test rosbag without replaying it."""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter, defaultdict

import rosbag2_py
from rclpy.serialization import deserialize_message
from rosidl_runtime_py.utilities import get_message


def yaw(q) -> float:
    return math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y*q.y + q.z*q.z))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("bag")
    args = parser.parse_args()
    reader = rosbag2_py.SequentialReader()
    reader.open(
        rosbag2_py.StorageOptions(uri=args.bag, storage_id="mcap"),
        rosbag2_py.ConverterOptions("", ""),
    )
    types = {item.name: item.type for item in reader.get_all_topics_and_types()}
    rows = defaultdict(list)
    while reader.has_next():
        topic, raw, stamp_ns = reader.read_next()
        try:
            message = deserialize_message(raw, get_message(types[topic]))
        except Exception as exc:
            rows[topic].append((stamp_ns * 1e-9, f"DESERIALIZE_ERROR:{exc}"))
            continue
        rows[topic].append((stamp_ns * 1e-9, message))

    trajectory_topic = "/trajectory_chunk/odom_from_start_position"
    trajectories = []
    for timestamp, message in rows[trajectory_topic]:
        try:
            trajectories.append((timestamp, json.loads(message.data)))
        except Exception:
            pass
    print(f"trajectory_messages={len(trajectories)}")
    if not trajectories:
        return 2
    command_time, command = trajectories[0]
    poses = command.get("poses") or []
    print(f"command_time={command_time:.6f} chunk_id={command.get('chunk_id')} poses={poses}")

    def summarize_pose(topic, field):
        samples = []
        for timestamp, message in rows[topic]:
            if isinstance(message, str) or timestamp < command_time - 0.2:
                continue
            pose = field(message)
            samples.append((timestamp, pose.position.x, pose.position.y, yaw(pose.orientation)))
        if not samples:
            print(f"{topic}: no samples")
            return
        start = min(samples, key=lambda item: abs(item[0] - command_time))
        end = samples[-1]
        dx, dy = end[1] - start[1], end[2] - start[2]
        forward = math.cos(start[3]) * dx + math.sin(start[3]) * dy
        left = -math.sin(start[3]) * dx + math.cos(start[3]) * dy
        yaw_delta = math.degrees(math.atan2(math.sin(end[3]-start[3]), math.cos(end[3]-start[3])))
        max_distance = max(math.hypot(item[1]-start[1], item[2]-start[2]) for item in samples)
        print(
            f"{topic}: samples={len(samples)} duration={end[0]-start[0]:.3f}s "
            f"start=({start[1]:.4f},{start[2]:.4f},{math.degrees(start[3]):.2f}deg) "
            f"end=({end[1]:.4f},{end[2]:.4f},{math.degrees(end[3]):.2f}deg) "
            f"delta={math.hypot(dx,dy):.4f}m forward={forward:.4f}m left={left:.4f}m "
            f"yaw_delta={yaw_delta:.2f}deg max_distance={max_distance:.4f}m"
        )

    summarize_pose("/tracked_pose", lambda message: message.pose)
    summarize_pose("/odom", lambda message: message.pose.pose)

    for topic in ("/cmd_vel_smoothed", "/chassis/cmd_vel"):
        samples = []
        for timestamp, message in rows[topic]:
            if isinstance(message, str) or timestamp < command_time:
                continue
            samples.append((timestamp, float(message.linear.x), float(message.angular.z)))
        nonzero = [item for item in samples if abs(item[1]) > 1e-4 or abs(item[2]) > 1e-4]
        print(
            f"{topic}: samples={len(samples)} nonzero={len(nonzero)} "
            f"max_linear={max((abs(x[1]) for x in samples), default=0):.4f} "
            f"max_angular={max((abs(x[2]) for x in samples), default=0):.4f}"
        )
        if nonzero:
            print(
                f"  nonzero_window={nonzero[-1][0]-nonzero[0][0]:.3f}s "
                f"first={nonzero[0][1:]} last={nonzero[-1][1:]}"
            )

    statuses = Counter()
    for timestamp, message in rows["/local_nav/system_status"]:
        if timestamp >= command_time and not isinstance(message, str):
            statuses[(int(message.status_code), str(message.status_string))] += 1
    print(f"system_status={dict(statuses)}")

    errors = Counter()
    for timestamp, message in rows["/local_nav/system_error"]:
        if timestamp >= command_time and not isinstance(message, str):
            for code, text in zip(message.error_code, message.error_string):
                errors[(int(code), str(text))] += 1
    print(f"system_errors={dict(errors)}")

    for topic in ("/plan", "/local_plan", "/trajectory_chunk", "/global_trajectory_chunk"):
        after = [item for item in rows[topic] if item[0] >= command_time]
        print(f"{topic}: messages_after_command={len(after)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
