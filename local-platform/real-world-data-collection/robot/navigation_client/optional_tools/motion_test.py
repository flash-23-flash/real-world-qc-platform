#!/usr/bin/env python3
"""Optional discrete-action and Ego-trajectory execution test."""

import argparse
import json
import math

import rclpy
from protocol.srv import ServiceSetBool, ServiceTrigger
from rclpy.node import Node
from std_msgs.msg import String


class MotionTest(Node):
    def __init__(self):
        super().__init__("internnav_motion_test")
        self.publisher = self.create_publisher(
            String, "/trajectory_chunk/odom_from_start_position", 10)
        self.odom_mode = self.create_client(ServiceSetBool, "/local_nav/trajchunk_by_odom")
        self.stop_client = self.create_client(ServiceTrigger, "/local_nav/stop_navigation_task")

    def call_set_bool(self, client, value, name):
        if not client.wait_for_service(timeout_sec=5.0):
            raise RuntimeError(f"service unavailable: {name}")
        request = ServiceSetBool.Request()
        request.data = value
        future = client.call_async(request)
        rclpy.spin_until_future_complete(self, future, timeout_sec=5.0)
        if not future.done() or future.result() is None or not future.result().res:
            raise RuntimeError(f"service failed: {name}")

    def stop(self):
        if self.stop_client.wait_for_service(timeout_sec=2.0):
            future = self.stop_client.call_async(ServiceTrigger.Request())
            rclpy.spin_until_future_complete(self, future, timeout_sec=2.0)

    def ego_poses(self, points):
        result = [[0.0, 0.0]]
        for point in points:
            if not isinstance(point, list) or len(point) < 2:
                raise ValueError("each Ego point must be [forward,left]")
            forward, left = float(point[0]), float(point[1])
            if not math.isfinite(forward) or not math.isfinite(left):
                raise ValueError("Ego point contains NaN or Inf")
            if math.hypot(forward, left) > 3.0:
                raise ValueError("each Ego point must be within 3 meters")
            result.append([forward, left])
        poses = []
        for index, point in enumerate(result):
            if index + 1 < len(result):
                nxt = result[index + 1]
                yaw = math.atan2(nxt[1]-point[1], nxt[0]-point[0])
            else:
                yaw = poses[-1][2] if poses else 0.0
            poses.append([point[0], point[1], yaw])
        return poses

    def discrete_poses(self, action, distance, angle_deg):
        if action == "forward":
            return [[0.0, 0.0, 0.0], [distance, 0.0, 0.0]]
        delta = math.radians(angle_deg) * (1 if action == "left" else -1)
        return [[0.0, 0.0, 0.0], [0.0, 0.0, delta]]

    def publish(self, poses):
        node_names = self.get_node_names()
        if "internnav_client_v2_navigate" in node_names or "internnav_client_v2" in node_names:
            raise RuntimeError(
                "navigation model client is running; stop it before motion testing")
        self.call_set_bool(self.odom_mode, True, "/local_nav/trajchunk_by_odom")
        deadline = self.get_clock().now().nanoseconds + 3_000_000_000
        while (self.publisher.get_subscription_count() == 0 and
               self.get_clock().now().nanoseconds < deadline):
            rclpy.spin_once(self, timeout_sec=0.1)
        if self.publisher.get_subscription_count() == 0:
            raise RuntimeError("Ego trajectory topic has no subscriber")
        now = self.get_clock().now().to_msg()
        payload = {"timestamp": {"sec": now.sec, "nanosec": now.nanosec},
                   "chunk_id": 0, "poses": poses}
        message = String()
        message.data = json.dumps(payload, separators=(",", ":"))
        self.publisher.publish(message)
        rclpy.spin_once(self, timeout_sec=0.2)
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def parse_args():
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="mode", required=True)
    discrete = subparsers.add_parser("discrete")
    discrete.add_argument("action", choices=("forward", "left", "right", "stop"))
    discrete.add_argument("--distance", type=float, default=0.25)
    discrete.add_argument("--angle-deg", type=float, default=15.0)
    ego = subparsers.add_parser("ego")
    ego.add_argument("points_json", help='e.g. [[0.2,0],[0.5,0.1]]')
    return parser.parse_args()


def main():
    args = parse_args()
    rclpy.init()
    node = MotionTest()
    try:
        if args.mode == "discrete" and args.action == "stop":
            node.stop()
            print("navigation stop requested")
            return
        if args.mode == "discrete":
            poses = node.discrete_poses(args.action, args.distance, args.angle_deg)
        else:
            points = json.loads(args.points_json)
            if not isinstance(points, list) or not points:
                raise ValueError("Ego trajectory must contain at least one point")
            poses = node.ego_poses(points)
        node.publish(poses)
    except KeyboardInterrupt:
        node.stop()
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
