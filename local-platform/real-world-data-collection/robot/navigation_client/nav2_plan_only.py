#!/usr/bin/env python3
"""Compute a Nav2 global path without starting navigation or moving the robot."""

from __future__ import annotations

import argparse
import json
import math
import threading
import time
from typing import Any

import rclpy
from action_msgs.msg import GoalStatus
from geometry_msgs.msg import PoseStamped
from nav_msgs.msg import Odometry
from nav2_msgs.action import ComputePathToPose
from nav2_msgs.srv import ClearCostmapAroundRobot
from rclpy.action import ActionClient
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data

from reference_path import sample_reference_path

RESULT_PREFIX = "PLAN_RESULT_JSON="

ERROR_HINTS = {
    203: "start is outside the map bounds",
    204: "goal is outside the map bounds",
    205: "start lies in an occupied cell",
    206: "goal lies in an occupied cell; select a free white map cell",
    207: "planner timed out",
    208: (
        "no collision-free path connects start and goal; the planner uses the live "
        "perception costmap, so a white cell on the static PGM may still be blocked "
        "or the robot footprint at the start may overlap an inflated obstacle"
    ),
    209: "goal lies in an unknown/unmapped cell; select a mapped white free cell",
}


class Nav2PlanningError(RuntimeError):
    """A planner action failure whose Nav2 error code can drive one recovery."""

    def __init__(self, message: str, error_code: int) -> None:
        super().__init__(message)
        self.error_code = int(error_code)


def yaw_to_quaternion(yaw: float) -> tuple[float, float, float, float]:
    half = yaw * 0.5
    return 0.0, 0.0, math.sin(half), math.cos(half)


def quaternion_yaw(rotation: Any) -> float:
    return math.atan2(
        2.0 * (float(rotation.w) * float(rotation.z) + float(rotation.x) * float(rotation.y)),
        1.0 - 2.0 * (float(rotation.y) ** 2 + float(rotation.z) ** 2),
    )


def pose_stamp_seconds(message: Any) -> float:
    stamp = message.header.stamp
    return float(stamp.sec) + float(stamp.nanosec) * 1e-9


def map_from_odom_transform(map_pose: PoseStamped, odom: Odometry) -> tuple[float, float, float]:
    """Return the planar T_map_odom derived from two base_link observations."""
    map_yaw = quaternion_yaw(map_pose.pose.orientation)
    odom_yaw = quaternion_yaw(odom.pose.pose.orientation)
    yaw = math.atan2(math.sin(map_yaw - odom_yaw), math.cos(map_yaw - odom_yaw))
    cosine, sine = math.cos(yaw), math.sin(yaw)
    odom_x = float(odom.pose.pose.position.x)
    odom_y = float(odom.pose.pose.position.y)
    translation_x = float(map_pose.pose.position.x) - (cosine * odom_x - sine * odom_y)
    translation_y = float(map_pose.pose.position.y) - (sine * odom_x + cosine * odom_y)
    return translation_x, translation_y, yaw


def transform_xy(point: list[float], transform: tuple[float, float, float]) -> list[float]:
    translation_x, translation_y, yaw = transform
    cosine, sine = math.cos(yaw), math.sin(yaw)
    x, y = float(point[0]), float(point[1])
    return [
        translation_x + cosine * x - sine * y,
        translation_y + sine * x + cosine * y,
        float(point[2]),
    ]


def path_payload(
    path: Any,
    transform: tuple[float, float, float] | None,
) -> dict[str, Any]:
    source_frame = str(path.header.frame_id or "").lstrip("/")
    points = [
        [float(p.pose.position.x), float(p.pose.position.y), float(p.pose.position.z)]
        for p in path.poses
    ]
    if source_frame == "odom":
        if transform is None:
            raise RuntimeError("Nav2 returned an odom path but T_map_odom is unavailable")
        points = [transform_xy(point, transform) for point in points]
        frame_id = "map"
    elif source_frame == "map":
        frame_id = "map"
    else:
        raise RuntimeError(
            f"Nav2 returned unsupported path frame {source_frame or '<empty>'}; expected map or odom"
        )
    return {
        "frame_id": frame_id,
        "source_frame_id": source_frame,
        "points": points,
        "count": len(points),
    }


class PlanOnlyNode(Node):
    def __init__(
        self,
        tracked_pose_topic: str,
        odom_topic: str,
        action_name: str,
        clear_costmap_service: str,
    ) -> None:
        super().__init__("internnav_plan_only")
        self.pose: PoseStamped | None = None
        self.pose_received_monotonic = 0.0
        self.pose_event = threading.Event()
        self.odom: Odometry | None = None
        self.odom_received_monotonic = 0.0
        self.odom_event = threading.Event()
        self.create_subscription(
            PoseStamped, tracked_pose_topic, self._pose_callback, qos_profile_sensor_data
        )
        self.create_subscription(
            Odometry, odom_topic, self._odom_callback, qos_profile_sensor_data
        )
        self.client = ActionClient(self, ComputePathToPose, action_name)
        self.clear_client = self.create_client(
            ClearCostmapAroundRobot, clear_costmap_service
        )

    def _pose_callback(self, message: PoseStamped) -> None:
        self.pose = message
        self.pose_received_monotonic = time.monotonic()
        self.pose_event.set()

    def _odom_callback(self, message: Odometry) -> None:
        self.odom = message
        self.odom_received_monotonic = time.monotonic()
        self.odom_event.set()

    def wait_for_pose(self, timeout_s: float) -> PoseStamped:
        deadline = time.monotonic() + timeout_s
        while rclpy.ok() and not self.pose_event.is_set() and time.monotonic() < deadline:
            rclpy.spin_once(self, timeout_sec=min(0.1, max(0.0, deadline - time.monotonic())))
        if self.pose is None:
            raise RuntimeError("/tracked_pose produced no sample; map localization is not ready")
        frame = str(self.pose.header.frame_id or "").lstrip("/")
        if frame != "map":
            raise RuntimeError(f"tracked pose frame must be map, got {frame or '<empty>'}")
        return self.pose

    def wait_for_pose_pair(
        self, timeout_s: float, maximum_skew_s: float
    ) -> tuple[PoseStamped, Odometry]:
        deadline = time.monotonic() + timeout_s
        while rclpy.ok() and time.monotonic() < deadline:
            if self.pose is not None and self.odom is not None:
                skew = abs(pose_stamp_seconds(self.pose) - pose_stamp_seconds(self.odom))
                if skew <= maximum_skew_s:
                    return self.pose, self.odom
            rclpy.spin_once(self, timeout_sec=min(0.05, max(0.0, deadline - time.monotonic())))
        if self.pose is None:
            raise RuntimeError("/tracked_pose produced no sample; map localization is not ready")
        if self.odom is None:
            raise RuntimeError("odometry produced no sample; T_map_odom cannot be calculated")
        skew = abs(pose_stamp_seconds(self.pose) - pose_stamp_seconds(self.odom))
        raise RuntimeError(
            f"tracked pose and odometry are not synchronized: skew={skew:.3f}s "
            f"> {maximum_skew_s:.3f}s"
        )

    def compute(
        self,
        goal_x: float,
        goal_y: float,
        goal_yaw: float,
        planner_id: str,
        timeout_s: float,
        force_update: bool,
        use_tracked_pose_start: bool,
        pose_sync_tolerance_s: float,
        endpoint_tolerance_m: float,
    ) -> dict[str, Any]:
        start, odom = self.wait_for_pose_pair(
            min(5.0, timeout_s), pose_sync_tolerance_s
        )
        transform = map_from_odom_transform(start, odom)
        if not self.client.wait_for_server(timeout_sec=min(5.0, timeout_s)):
            raise RuntimeError(
                "Nav2 compute_path_to_pose action is unavailable; start localization/navigation modules"
            )

        now = self.get_clock().now().to_msg()
        goal_pose = PoseStamped()
        goal_pose.header.frame_id = "map"
        goal_pose.header.stamp = now
        goal_pose.pose.position.x = float(goal_x)
        goal_pose.pose.position.y = float(goal_y)
        qx, qy, qz, qw = yaw_to_quaternion(float(goal_yaw))
        goal_pose.pose.orientation.x = qx
        goal_pose.pose.orientation.y = qy
        goal_pose.pose.orientation.z = qz
        goal_pose.pose.orientation.w = qw

        request = ComputePathToPose.Goal()
        request.goal = goal_pose
        request.start = start
        # Prefer Nav2's own TF-derived base_link pose.  Supplying /tracked_pose as
        # an explicit start bypasses vendor-side current-pose handling and can be
        # inconsistent with the costmap snapshot used by planner_server.
        request.use_start = bool(use_tracked_pose_start)
        request.planner_id = planner_id
        # The robot vendor extends ComputePathToPose with this field.  Without it,
        # planner_server may use an older private costmap even though the published
        # /perception_costmap/global_costmap already contains fresh free cells.
        if hasattr(request, "force_update"):
            request.force_update = bool(force_update)

        sent = self.client.send_goal_async(request)
        rclpy.spin_until_future_complete(self, sent, timeout_sec=timeout_s)
        handle = sent.result() if sent.done() else None
        if handle is None or not handle.accepted:
            raise RuntimeError("Nav2 planner rejected the compute-only goal")
        result_future = handle.get_result_async()
        rclpy.spin_until_future_complete(self, result_future, timeout_sec=timeout_s)
        wrapped = result_future.result() if result_future.done() else None
        if wrapped is None:
            handle.cancel_goal_async()
            raise RuntimeError(f"Nav2 planning timed out after {timeout_s:.1f}s")
        if wrapped.status != GoalStatus.STATUS_SUCCEEDED:
            error_code = int(getattr(wrapped.result, "error_code", 0))
            detail = getattr(wrapped.result, "error_msg", "") or f"status={wrapped.status}"
            hint = ERROR_HINTS.get(error_code)
            if hint:
                detail = f"{detail} (error_code={error_code}): {hint}"
            raise Nav2PlanningError(f"Nav2 planning failed: {detail}", error_code)
        payload = path_payload(wrapped.result.path, transform)
        if payload["count"] < 2:
            raise RuntimeError("Nav2 returned an empty or one-point global path")
        payload["start"] = payload["points"][0]
        payload["goal"] = payload["points"][-1]
        expected_start = [float(start.pose.position.x), float(start.pose.position.y)]
        start_error = math.hypot(
            payload["start"][0] - expected_start[0],
            payload["start"][1] - expected_start[1],
        )
        goal_error = math.hypot(
            payload["goal"][0] - float(goal_x),
            payload["goal"][1] - float(goal_y),
        )
        payload["start_error_m"] = start_error
        payload["goal_error_m"] = goal_error
        payload["map_from_odom"] = {
            "translation": [transform[0], transform[1]],
            "yaw": transform[2],
            "pose_odom_skew_s": abs(pose_stamp_seconds(start) - pose_stamp_seconds(odom)),
        }
        if start_error > endpoint_tolerance_m or goal_error > endpoint_tolerance_m:
            raise RuntimeError(
                "Nav2 path coordinate validation failed after odom->map conversion: "
                f"start_error={start_error:.3f}m, goal_error={goal_error:.3f}m, "
                f"limit={endpoint_tolerance_m:.3f}m"
            )
        payload["planner_id"] = planner_id
        return payload

    def clear_around_robot(self, reset_distance: float, timeout_s: float) -> None:
        if reset_distance <= 0:
            raise ValueError("clear-start distance must be positive")
        wait_s = min(3.0, timeout_s)
        if not self.clear_client.wait_for_service(timeout_sec=wait_s):
            raise RuntimeError(
                "Nav2 start recovery service is unavailable: "
                f"{self.clear_client.srv_name}"
            )
        request = ClearCostmapAroundRobot.Request()
        request.reset_distance = float(reset_distance)
        future = self.clear_client.call_async(request)
        rclpy.spin_until_future_complete(self, future, timeout_sec=wait_s)
        if not future.done() or future.result() is None:
            raise RuntimeError(
                f"timed out clearing {reset_distance:.2f}m around the robot start"
            )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--goal-x", type=float, required=True)
    parser.add_argument("--goal-y", type=float, required=True)
    parser.add_argument("--goal-yaw", type=float, default=0.0)
    parser.add_argument("--planner-id", default="ThetaStar")
    parser.add_argument("--action-name", default="/compute_path_to_pose")
    parser.add_argument("--tracked-pose-topic", default="/tracked_pose")
    parser.add_argument("--odom-topic", default="/odom")
    parser.add_argument(
        "--clear-costmap-service",
        default="/perception_costmap/clear_around_robot_on_map_costmap",
    )
    parser.add_argument("--timeout-s", type=float, default=15.0)
    parser.add_argument("--pose-sync-tolerance-s", type=float, default=0.25)
    parser.add_argument("--endpoint-tolerance-m", type=float, default=0.75)
    parser.add_argument(
        "--force-update",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="force planner_server to refresh its live costmap before planning",
    )
    parser.add_argument(
        "--use-tracked-pose-start",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="use /tracked_pose as an explicit start instead of Nav2's current TF pose",
    )
    parser.add_argument(
        "--clear-start-on-failure",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="on START_OCCUPIED/NO_VALID_PATH, clear only around the robot and retry once",
    )
    parser.add_argument("--clear-start-distance-m", type=float, default=0.6)
    parser.add_argument("--sampling-mode", choices=("fixed_count", "spacing"), default="fixed_count")
    parser.add_argument("--fixed-count", type=int, default=5)
    parser.add_argument("--spacing-m", type=float, default=3.0)
    args = parser.parse_args()

    rclpy.init()
    node = PlanOnlyNode(
        args.tracked_pose_topic,
        args.odom_topic,
        args.action_name,
        args.clear_costmap_service,
    )
    try:
        total_started = time.monotonic()
        nav2_started = time.monotonic()
        recovery = {"attempted": False, "succeeded": False}
        try:
            raw_path = node.compute(
                args.goal_x,
                args.goal_y,
                args.goal_yaw,
                args.planner_id,
                args.timeout_s,
                args.force_update,
                args.use_tracked_pose_start,
                args.pose_sync_tolerance_s,
                args.endpoint_tolerance_m,
            )
        except Nav2PlanningError as first_error:
            recoverable = first_error.error_code in (205, 208)
            if not args.clear_start_on_failure or not recoverable:
                raise
            recovery.update({
                "attempted": True,
                "first_error_code": first_error.error_code,
                "clear_distance_m": args.clear_start_distance_m,
                "service": args.clear_costmap_service,
            })
            node.clear_around_robot(args.clear_start_distance_m, args.timeout_s)
            raw_path = node.compute(
                args.goal_x,
                args.goal_y,
                args.goal_yaw,
                args.planner_id,
                args.timeout_s,
                True,
                args.use_tracked_pose_start,
                args.pose_sync_tolerance_s,
                args.endpoint_tolerance_m,
            )
            recovery["succeeded"] = True
        nav2_compute_s = time.monotonic() - nav2_started
        sampling_started = time.monotonic()
        reference_path = sample_reference_path(
            raw_path["points"], args.sampling_mode, args.fixed_count, args.spacing_m
        )
        sampling_s = time.monotonic() - sampling_started
        print(RESULT_PREFIX + json.dumps({
            "ok": True,
            "execution_started": False,
            "raw_path": raw_path,
            "reference_path": reference_path,
            "start_recovery": recovery,
            "sampling": {
                "mode": args.sampling_mode,
                "fixed_count": args.fixed_count,
                "spacing_m": args.spacing_m,
            },
            "timing": {
                "nav2_compute_s": nav2_compute_s,
                "sampling_s": sampling_s,
                "total_s": time.monotonic() - total_started,
            },
        }, separators=(",", ":")), flush=True)
        return 0
    except Exception as exc:
        print(RESULT_PREFIX + json.dumps({
            "ok": False,
            "execution_started": False,
            "error": str(exc),
        }, separators=(",", ":")), flush=True)
        return 2
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
