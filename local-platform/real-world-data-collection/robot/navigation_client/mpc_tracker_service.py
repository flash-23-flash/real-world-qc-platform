#!/usr/bin/env python3
"""ROS2 MPC trajectory tracker for InternNav Ego trajectory chunks.

Command topic (`std_msgs/String`): `/internnav/mpc_tracker/command`

Track command::

    {"type":"track", "command_id":"...", "poses":[[x,y,yaw], ...]}

Stop command::

    {"type":"stop", "reason":"..."}

`poses` are absolute points in the command-time base_link frame.  The service
captures the current odometry pose, converts them to odom, and directly publishes
Twist commands on `/chassis/cmd_vel` at 10 Hz.
"""

from __future__ import annotations

import argparse
import json
import math
import threading
import time
from typing import Any

import casadi as ca
import numpy as np
import rclpy
from geometry_msgs.msg import Twist
from nav_msgs.msg import Odometry
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from std_msgs.msg import String


def wrap_angle(value: float) -> float:
    return math.atan2(math.sin(value), math.cos(value))


class MpcController:
    """Unicycle MPC adapted from scripts/realworld/internnav_client/controllers.py."""

    def __init__(
        self, horizon: int = 20, dt: float = 0.1, desired_v: float = 0.3,
        v_max: float = 0.4, w_max: float = 0.4, ref_gap: int = 4,
    ) -> None:
        self.horizon = int(horizon)
        self.dt = float(dt)
        self.desired_v = float(desired_v)
        self.v_max = float(v_max)
        self.w_max = float(w_max)
        self.ref_gap = int(ref_gap)
        self.reference_count = self.horizon // self.ref_gap + 1
        self.path = np.empty((0, 2), dtype=np.float64)
        self.last_states: np.ndarray | None = None
        self.last_controls: np.ndarray | None = None

        opti = ca.Opti()
        controls = opti.variable(self.horizon, 2)
        states = opti.variable(self.horizon + 1, 3)
        initial = opti.parameter(3)
        references = opti.parameter(self.reference_count, 3)
        opti.subject_to(states[0, :] == initial.T)
        for index in range(self.horizon):
            theta = states[index, 2]
            derivative = ca.horzcat(
                controls[index, 0] * ca.cos(theta),
                controls[index, 0] * ca.sin(theta),
                controls[index, 1],
            )
            opti.subject_to(states[index + 1, :] == states[index, :] + derivative * self.dt)
        objective = 0
        q = np.diag([10.0, 10.0, 0.15])
        r = np.diag([0.05, 0.2])
        for index in range(self.horizon):
            objective += ca.mtimes([controls[index, :], r, controls[index, :].T])
            if index % self.ref_gap == 0:
                ref_index = index // self.ref_gap
                error = states[index, :] - references[ref_index, :]
                objective += ca.mtimes([error, q, error.T])
        opti.minimize(objective)
        opti.subject_to(opti.bounded(0.0, controls[:, 0], self.v_max))
        opti.subject_to(opti.bounded(-self.w_max, controls[:, 1], self.w_max))
        opti.solver("ipopt", {
            "ipopt.max_iter": 80,
            "ipopt.print_level": 0,
            "ipopt.acceptable_tol": 1e-5,
            "print_time": 0,
        })
        self.opti = opti
        self.controls = controls
        self.states = states
        self.initial = initial
        self.references = references

    def set_path(self, path: np.ndarray) -> None:
        path = np.asarray(path, dtype=np.float64)
        if path.ndim != 2 or path.shape[1] != 2 or len(path) < 2:
            raise ValueError("MPC path must contain at least two XY points")
        keep = np.concatenate(([True], np.linalg.norm(np.diff(path, axis=0), axis=1) > 1e-5))
        path = path[keep]
        if len(path) < 2:
            raise ValueError("MPC path has no motion after duplicate removal")
        segment = np.linalg.norm(np.diff(path, axis=0), axis=1)
        distance = np.concatenate(([0.0], np.cumsum(segment)))
        sample = np.linspace(0.0, float(distance[-1]), max(100, len(path) * 40))
        self.path = np.column_stack((
            np.interp(sample, distance, path[:, 0]),
            np.interp(sample, distance, path[:, 1]),
        ))

    def reference(self, pose: np.ndarray) -> np.ndarray:
        nearest = int(np.argmin(np.linalg.norm(self.path - pose[:2], axis=1)))
        remaining = self.path[nearest:]
        segment = np.linalg.norm(np.diff(remaining, axis=0), axis=1)
        distance = np.concatenate(([0.0], np.cumsum(segment)))
        spacing = self.desired_v * self.ref_gap * self.dt
        targets = np.arange(self.reference_count, dtype=np.float64) * spacing
        targets = np.minimum(targets, float(distance[-1]))
        xy = np.column_stack((
            np.interp(targets, distance, remaining[:, 0]),
            np.interp(targets, distance, remaining[:, 1]),
        ))
        yaw = np.empty(len(xy), dtype=np.float64)
        for index in range(len(xy)):
            a = xy[index]
            b = xy[min(index + 1, len(xy) - 1)]
            yaw[index] = math.atan2(b[1] - a[1], b[0] - a[0]) if np.linalg.norm(b-a) > 1e-6 else pose[2]
        return np.column_stack((xy, yaw))

    def solve(self, pose: np.ndarray) -> tuple[float, float]:
        refs = self.reference(pose)
        self.opti.set_value(self.initial, pose)
        self.opti.set_value(self.references, refs)
        self.opti.set_initial(
            self.controls,
            np.zeros((self.horizon, 2)) if self.last_controls is None else self.last_controls,
        )
        self.opti.set_initial(
            self.states,
            np.tile(pose, (self.horizon + 1, 1)) if self.last_states is None else self.last_states,
        )
        solution = self.opti.solve()
        self.last_controls = np.asarray(solution.value(self.controls), dtype=np.float64)
        self.last_states = np.asarray(solution.value(self.states), dtype=np.float64)
        return float(self.last_controls[0, 0]), float(self.last_controls[0, 1])


class MpcTrackerService(Node):
    def __init__(self, args: argparse.Namespace) -> None:
        super().__init__("internnav_mpc_tracker")
        self.lock = threading.Lock()
        self.pose: np.ndarray | None = None
        self.path: np.ndarray | None = None
        self.goal: np.ndarray | None = None
        self.active = False
        self.command_id = ""
        self.last_command_at = 0.0
        # 当前 chunk 的执行进度统计（用于「跟了几步/走到第几个点才切换」的日志）
        self.control_ticks = 0        # 已下发的控制 tick 数（10Hz）
        self.max_reached_idx = -1     # 在当前 path 上到达过的最靠后点下标
        self.command_timeout_s = float(args.command_timeout_s)
        self.goal_tolerance_m = float(args.goal_tolerance_m)
        self.controller = MpcController(
            horizon=args.horizon, dt=args.period_s, desired_v=args.desired_v,
            v_max=args.max_linear, w_max=args.max_angular, ref_gap=args.ref_gap,
        )
        self.velocity = self.create_publisher(Twist, args.cmd_vel_topic, 10)
        self.status = self.create_publisher(String, "/internnav/mpc_tracker/status", 10)
        self.create_subscription(
            String, "/internnav/mpc_tracker/command", self.command_callback, 10,
        )
        self.create_subscription(Odometry, args.odom_topic, self.odom_callback, qos_profile_sensor_data)
        self.create_timer(float(args.period_s), self.control_callback)
        self.get_logger().warning(
            f"MPC tracker directly controls {args.cmd_vel_topic}; max_v={args.max_linear}, "
            f"max_w={args.max_angular}"
        )

    def odom_callback(self, message: Odometry) -> None:
        p, q = message.pose.pose.position, message.pose.pose.orientation
        yaw = math.atan2(2.0 * (q.w*q.z + q.x*q.y), 1.0 - 2.0 * (q.y*q.y + q.z*q.z))
        with self.lock:
            self.pose = np.array([p.x, p.y, yaw], dtype=np.float64)

    def publish_zero(self) -> None:
        if rclpy.ok():
            self.velocity.publish(Twist())

    def publish_status(self, state: str, **details: Any) -> None:
        message = String()
        message.data = json.dumps({
            "state": state, "command_id": self.command_id,
            "timestamp": time.time(), **details,
        }, separators=(",", ":"))
        self.status.publish(message)

    def log_chunk_progress(self, reason: str, next_id: str = "") -> None:
        """打印当前 chunk 在被替换/停止前，MPC 执行了多少步、走到第几个点。"""
        n = int(len(self.path)) if self.path is not None else 0
        dt = self.controller.dt
        secs = self.control_ticks * dt
        hz = (1.0 / dt) if dt > 0 else 0.0
        tail = f" -> next id={next_id}" if next_id else ""
        self.get_logger().info(
            f"[chunk] id={self.command_id} executed {self.control_ticks} control ticks "
            f"(~{secs:.2f}s @ {hz:.0f}Hz), reached point {self.max_reached_idx + 1}/{n}, "
            f"reason={reason}{tail}"
        )
        self.publish_status(
            "chunk_progress", ticks=int(self.control_ticks),
            reached_point=int(self.max_reached_idx + 1), total_points=n,
            seconds=round(float(secs), 3), reason=reason, next_command_id=next_id,
        )

    def stop(self, reason: str) -> None:
        if self.active and self.path is not None:
            self.log_chunk_progress(reason)
        with self.lock:
            self.active = False
            self.path = None
            self.goal = None
            self.control_ticks = 0
            self.max_reached_idx = -1
        self.publish_zero()
        self.publish_status("stopped", reason=reason)

    def command_callback(self, message: String) -> None:
        try:
            command = json.loads(message.data)
            kind = str(command.get("type", "track"))
            if kind == "stop":
                self.stop(str(command.get("reason", "requested")))
                return
            if kind != "track":
                raise ValueError(f"unsupported command type: {kind}")
            poses = np.asarray(command.get("poses"), dtype=np.float64)
            if poses.ndim != 2 or poses.shape[1] < 2 or len(poses) < 2:
                raise ValueError("poses must have shape [N,>=2], N>=2")
            with self.lock:
                if self.pose is None:
                    raise ValueError("odometry is not ready")
                origin = self.pose.copy()
            cosine, sine = math.cos(origin[2]), math.sin(origin[2])
            world = np.column_stack((
                origin[0] + cosine*poses[:, 0] - sine*poses[:, 1],
                origin[1] + sine*poses[:, 0] + cosine*poses[:, 1],
            ))
            self.controller.set_path(world)
            new_id = str(command.get("command_id", ""))
            # 新 chunk 到达前，先记录上一条 chunk 跟了几步 / 到第几个点
            if self.active and self.path is not None:
                self.log_chunk_progress("replaced", next_id=new_id)
            with self.lock:
                self.path = world
                self.goal = world[-1].copy()
                self.command_id = new_id
                self.last_command_at = time.monotonic()
                self.active = True
                self.control_ticks = 0
                self.max_reached_idx = -1
            self.publish_status("tracking", points=len(world))
        except Exception as exc:
            self.get_logger().error(f"invalid MPC command: {exc}")
            self.stop(f"invalid_command:{exc}")

    def control_callback(self) -> None:
        with self.lock:
            if not self.active or self.pose is None or self.goal is None:
                return
            pose, goal = self.pose.copy(), self.goal.copy()
            path = self.path.copy() if self.path is not None else None
            command_age = time.monotonic() - self.last_command_at
        if command_age > self.command_timeout_s:
            self.stop("command_timeout")
            return
        distance = float(np.linalg.norm(pose[:2] - goal))
        if distance <= self.goal_tolerance_m:
            self.stop("goal_reached")
            return
        try:
            linear, angular = self.controller.solve(pose)
            command = Twist()
            command.linear.x = linear
            command.angular.z = angular
            self.velocity.publish(command)
            # 本 tick 成功下发速度 → 计入当前 chunk 的执行进度
            self.control_ticks += 1
            if path is not None and len(path) > 0:
                nearest = int(np.argmin(np.linalg.norm(path - pose[:2], axis=1)))
                if nearest > self.max_reached_idx:
                    self.max_reached_idx = nearest
        except Exception as exc:
            self.get_logger().error(f"MPC solve failed: {exc}")
            self.stop(f"solve_failed:{exc}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cmd-vel-topic", default="/chassis/cmd_vel")
    parser.add_argument("--odom-topic", default="/odom")
    parser.add_argument("--period-s", type=float, default=0.1)
    parser.add_argument("--horizon", type=int, default=20)
    parser.add_argument("--ref-gap", type=int, default=4)
    parser.add_argument("--desired-v", type=float, default=0.3)
    parser.add_argument("--max-linear", type=float, default=0.4)
    parser.add_argument("--max-angular", type=float, default=0.4)
    parser.add_argument("--goal-tolerance-m", type=float, default=0.08)
    parser.add_argument("--command-timeout-s", type=float, default=3.0)
    args = parser.parse_args()
    rclpy.init()
    node = MpcTrackerService(args)
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    except rclpy.executors.ExternalShutdownException:
        pass
    except rclpy.exceptions.ROSInterruptException:
        pass
    except Exception:
        if rclpy.ok():
            raise
    finally:
        if rclpy.ok():
            node.stop("shutdown")
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
