#!/usr/bin/env python3
"""ROS publisher driven by newline JSON commands from the 8092 dashboard.

The browser sends a command repeatedly while a key is held.  If either the
browser, HTTP backend, SSH connection or this pipe stalls, the watchdog sends
zero velocity.  This is a convenience teleop, not a replacement for the
physical emergency stop.
"""

from __future__ import annotations

import argparse
import json
import select
import sys
import time

import rclpy
from geometry_msgs.msg import Twist


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--topic", default="/chassis/cmd_vel")
    parser.add_argument("--watchdog-s", type=float, default=0.20)
    parser.add_argument("--rate-hz", type=float, default=20.0)
    parser.add_argument("--max-linear", type=float, default=0.50)
    parser.add_argument("--max-angular", type=float, default=0.50)
    args = parser.parse_args()

    rclpy.init()
    node = rclpy.create_node("internnav_web_keyboard_teleop")
    publisher = node.create_publisher(Twist, args.topic, 10)
    linear = angular = 0.0
    active = False
    deadline = 0.0
    stop_frames = 0
    period = 1.0 / max(1.0, args.rate_hz)

    try:
        while rclpy.ok():
            readable, _, _ = select.select([sys.stdin], [], [], period)
            if readable:
                line = sys.stdin.readline()
                if not line:
                    break
                try:
                    command = json.loads(line)
                    linear = max(-args.max_linear, min(args.max_linear, float(command["linear"])))
                    angular = max(-args.max_angular, min(args.max_angular, float(command["angular"])))
                    active = bool(command.get("active", True))
                    if active:
                        deadline = time.monotonic() + args.watchdog_s
                        stop_frames = 0
                    else:
                        linear = angular = 0.0
                        deadline = 0.0
                        # Send a short reliable stop burst, then release the topic.
                        stop_frames = 5
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    node.get_logger().warning(f"ignored invalid web teleop command: {exc}")
                    linear = angular = 0.0
                    active = False
                    deadline = 0.0
                    stop_frames = 5
            if active and time.monotonic() >= deadline:
                linear = angular = 0.0
                active = False
                stop_frames = 5
            if active or stop_frames > 0:
                message = Twist()
                message.linear.x = linear
                message.angular.z = angular
                publisher.publish(message)
                if not active:
                    stop_frames -= 1
            rclpy.spin_once(node, timeout_sec=0.0)
    finally:
        stop = Twist()
        for _ in range(10):
            publisher.publish(stop)
            time.sleep(0.02)
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
