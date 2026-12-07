#!/usr/bin/env python3
"""Optional read-only probe for the global costmap used by Nav2."""

from __future__ import annotations

import argparse
import math
import time

import rclpy
from nav2_msgs.msg import Costmap
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--topic", default="/perception_costmap/global_costmap_raw")
    parser.add_argument("--point", nargs=2, type=float, action="append", default=[])
    parser.add_argument("--timeout-s", type=float, default=5.0)
    args = parser.parse_args()

    rclpy.init()
    node = Node("internnav_costmap_probe")
    received: list[Costmap] = []
    qos = QoSProfile(depth=1)
    qos.reliability = ReliabilityPolicy.RELIABLE
    qos.durability = DurabilityPolicy.TRANSIENT_LOCAL
    node.create_subscription(Costmap, args.topic, received.append, qos)
    deadline = time.monotonic() + args.timeout_s
    while not received and time.monotonic() < deadline:
        rclpy.spin_once(node, timeout_sec=0.1)
    if not received:
        raise RuntimeError(f"no costmap received from {args.topic}")

    message = received[-1]
    meta = message.metadata
    width, height = int(meta.size_x), int(meta.size_y)
    resolution = float(meta.resolution)
    origin_x = float(meta.origin.position.x)
    origin_y = float(meta.origin.position.y)
    data = message.data
    print(
        f"topic={args.topic} frame={message.header.frame_id} size={width}x{height} "
        f"resolution={resolution:.4f} origin=({origin_x:.3f},{origin_y:.3f})"
    )
    for world_x, world_y in args.point:
        mx = math.floor((world_x - origin_x) / resolution)
        my = math.floor((world_y - origin_y) / resolution)
        if not (0 <= mx < width and 0 <= my < height):
            print(f"point=({world_x:.3f},{world_y:.3f}) cell=({mx},{my}) OUT_OF_BOUNDS")
            continue
        cost = int(data[my * width + mx])
        counts: dict[int, int] = {}
        radius_cells = max(1, math.ceil(0.6 / resolution))
        minimum_distance = None
        nearest_lethal = None
        for dy in range(-radius_cells, radius_cells + 1):
            for dx in range(-radius_cells, radius_cells + 1):
                x, y = mx + dx, my + dy
                if not (0 <= x < width and 0 <= y < height):
                    continue
                value = int(data[y * width + x])
                counts[value] = counts.get(value, 0) + 1
                if value >= 253:
                    distance = math.hypot(dx, dy) * resolution
                    if minimum_distance is None or distance < minimum_distance:
                        minimum_distance = distance
                        nearest_lethal = (
                            origin_x + (x + 0.5) * resolution,
                            origin_y + (y + 0.5) * resolution,
                        )
        lethal = sum(n for value, n in counts.items() if value >= 253)
        inflated = sum(n for value, n in counts.items() if 1 <= value < 253)
        print(
            f"point=({world_x:.3f},{world_y:.3f}) cell=({mx},{my}) cost={cost} "
            f"within_0.6m: lethal={lethal} inflated={inflated} "
            f"nearest_lethal_m={minimum_distance if minimum_distance is not None else 'none'} "
            f"nearest_lethal_world={nearest_lethal}"
        )

    node.destroy_node()
    rclpy.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
