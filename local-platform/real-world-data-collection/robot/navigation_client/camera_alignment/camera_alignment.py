#!/usr/bin/env python3
"""Standalone tool to inspect calibration and align the movable head camera.

Default mode is strictly read-only. The chassis camera is fixed and is never
commanded. Head motion requires the explicit --apply flag.
"""

from __future__ import annotations

import argparse
import math
import time
from pathlib import Path

import numpy as np
import rclpy
import yaml
from controller_manager_msgs.srv import SwitchController
from protocol.srv import HeadPanTiltControl
from rclpy.node import Node
from sensor_msgs.msg import CameraInfo, JointState
from std_msgs.msg import Float64MultiArray
from tf2_ros import Buffer, TransformListener


def matrix_from_transform(transform) -> np.ndarray:
    t, q = transform.translation, transform.rotation
    x, y, z, w = q.x, q.y, q.z, q.w
    rotation = np.asarray([
        [1 - 2 * (y*y + z*z), 2 * (x*y - z*w), 2 * (x*z + y*w)],
        [2 * (x*y + z*w), 1 - 2 * (x*x + z*z), 2 * (y*z - x*w)],
        [2 * (x*z - y*w), 2 * (y*z + x*w), 1 - 2 * (x*x + y*y)],
    ])
    result = np.eye(4)
    result[:3, :3] = rotation
    result[:3, 3] = [t.x, t.y, t.z]
    return result


class CameraAlignment(Node):
    def __init__(self, cfg: dict, apply: bool) -> None:
        super().__init__("internnav_camera_alignment")
        self.cfg = cfg
        self.infos: dict[str, CameraInfo] = {}
        self.joints: JointState | None = None
        self.lift_joints: JointState | None = None
        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)
        self.create_subscription(CameraInfo, "/camera_head_front/color/camera_info",
                                 lambda msg: self.infos.__setitem__("head", msg), 10)
        self.create_subscription(CameraInfo, "/camera_chassis_front/color/camera_info",
                                 lambda msg: self.infos.__setitem__("chassis", msg), 10)
        self.create_subscription(JointState, cfg["head_joint_topic"], self._joint_cb, 10)
        self.create_subscription(JointState, cfg["lift_joint_topic"], self._lift_joint_cb, 10)
        self.client = self.create_client(HeadPanTiltControl, cfg["head_control_service"]) if apply else None
        self.lift_client = None

    def _joint_cb(self, msg: JointState) -> None:
        self.joints = msg

    def _lift_joint_cb(self, msg: JointState) -> None:
        self.lift_joints = msg

    def wait_for_data(self, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while rclpy.ok() and time.monotonic() < deadline:
            rclpy.spin_once(self, timeout_sec=0.1)
            if len(self.infos) == 2 and self.joints is not None and self.lift_joints is not None:
                return
        raise RuntimeError("timed out waiting for CameraInfo and /head/joint_states")

    def joint_positions(self) -> dict[str, float]:
        assert self.joints is not None
        return dict(zip(self.joints.name, self.joints.position))

    def lift_position(self) -> float:
        assert self.lift_joints is not None
        joints = dict(zip(self.lift_joints.name, self.lift_joints.position))
        return float(joints["lift_joint"])

    def report(self) -> None:
        print("Camera alignment report (read-only):")
        for name, frame_key in (("head", "head_frame"), ("chassis", "chassis_frame")):
            info = self.infos[name]
            target = self.cfg["simulation"][name]
            source_k = np.asarray(info.k).reshape(3, 3)
            target_k = np.asarray(target["k"]).reshape(3, 3)
            print(f"\n[{name}] live={info.width}x{info.height}, target={target['width']}x{target['height']}")
            print(f"  live K: fx={source_k[0,0]:.3f} fy={source_k[1,1]:.3f} "
                  f"cx={source_k[0,2]:.3f} cy={source_k[1,2]:.3f}")
            print(f"  target K: fx={target_k[0,0]:.3f} fy={target_k[1,1]:.3f} "
                  f"cx={target_k[0,2]:.3f} cy={target_k[1,2]:.3f}")
            try:
                tf = self.tf_buffer.lookup_transform(self.cfg["base_frame"], self.cfg[frame_key], rclpy.time.Time())
                live = matrix_from_transform(tf.transform)
                expected = np.asarray(target["t_base_camera"], dtype=float)
                translation_error = np.linalg.norm(live[:3, 3] - expected[:3, 3])
                rotation_error = math.degrees(math.acos(np.clip((np.trace(live[:3,:3].T @ expected[:3,:3])-1)/2, -1, 1)))
                print(f"  extrinsic error: translation={translation_error:.4f} m, rotation={rotation_error:.3f} deg")
                print(f"  live translation: {live[:3,3].round(4).tolist()}")
            except Exception as exc:
                print(f"  TF unavailable: {exc}")
        print(f"\nhead joints: {self.joint_positions()}")
        print(f"lift_joint: {self.lift_position():.4f} m; target={self.cfg['target_lift']['position_m']:.4f} m")

    def apply_head_target(self) -> None:
        target, limits = self.cfg["target_head_joint"], self.cfg["limits"]
        yaw, pitch = float(target["yaw_rad"]), float(target["pitch_rad"])
        if not limits["yaw_rad"][0] <= yaw <= limits["yaw_rad"][1]:
            raise ValueError("target yaw exceeds configured safety limits")
        if not limits["pitch_rad"][0] <= pitch <= limits["pitch_rad"][1]:
            raise ValueError("target pitch exceeds configured safety limits")
        assert self.client is not None
        if not self.client.wait_for_service(timeout_sec=5.0):
            raise RuntimeError("head pan/tilt service unavailable")
        request = HeadPanTiltControl.Request()
        request.yaw_position = yaw
        request.yaw_velocity = float(target["yaw_velocity_rad_s"])
        request.pitch_position = pitch
        request.pitch_velocity = float(target["pitch_velocity_rad_s"])
        print(f"APPLY head target yaw={yaw:.4f}, pitch={pitch:.4f} rad")
        future = self.client.call_async(request)
        rclpy.spin_until_future_complete(self, future, timeout_sec=10.0)
        if not future.done() or future.result() is None or not future.result().res:
            raise RuntimeError("head pan/tilt command failed")
        deadline = time.monotonic() + 10.0
        tolerance = float(limits["position_tolerance_rad"])
        while time.monotonic() < deadline:
            rclpy.spin_once(self, timeout_sec=0.1)
            joints = self.joint_positions()
            if (abs(joints.get("head_yaw_joint", 999) - yaw) <= tolerance and
                    abs(joints.get("head_pitch_joint", 999) - pitch) <= tolerance):
                print(f"Head target reached: {joints}")
                return
        raise RuntimeError(f"head did not reach target; current={self.joint_positions()}")

    def apply_lift_target(self) -> None:
        target = self.cfg["target_lift"]
        position = float(target["position_m"])
        if not float(target["min_m"]) <= position <= float(target["max_m"]):
            raise ValueError("target lift exceeds configured safety limits")
        switch = self.create_client(SwitchController, self.cfg["lift_controller_switch_service"])
        if not switch.wait_for_service(timeout_sec=5.0):
            raise RuntimeError("controller switch service unavailable")
        publisher = self.create_publisher(Float64MultiArray, self.cfg["lift_command_topic"], 10)

        def switch_controller(activate: bool) -> None:
            request = SwitchController.Request()
            request.activate_controllers = [self.cfg["lift_controller"]] if activate else []
            request.deactivate_controllers = [] if activate else [self.cfg["lift_controller"]]
            request.strictness = SwitchController.Request.STRICT
            request.activate_asap = True
            request.timeout.sec = 5
            future = switch.call_async(request)
            rclpy.spin_until_future_complete(self, future, timeout_sec=8.0)
            response = future.result() if future.done() else None
            if response is None or not response.ok:
                detail = response.message if response is not None else "timeout"
                raise RuntimeError(f"controller switch failed: {detail}")

        print(f"APPLY lift target {position:.4f} m (current={self.lift_position():.4f} m)")
        switch_controller(True)
        try:
            deadline = time.monotonic() + 15.0
            command = Float64MultiArray(data=[position])
            while time.monotonic() < deadline:
                publisher.publish(command)
                rclpy.spin_once(self, timeout_sec=0.1)
                if abs(self.lift_position() - position) <= float(target["position_tolerance_m"]):
                    print(f"Lift target reached: {self.lift_position():.4f} m")
                    return
            raise RuntimeError(f"lift did not reach target; current={self.lift_position():.4f} m")
        finally:
            switch_controller(False)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(Path(__file__).with_name("camera_alignment.yaml")))
    parser.add_argument("--apply", action="store_true", help="physically move head camera")
    parser.add_argument("--apply-lift", action="store_true", help="physically lower/raise the lift")
    args = parser.parse_args()
    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    rclpy.init()
    node = CameraAlignment(cfg, args.apply)
    try:
        node.wait_for_data()
        node.report()
        if args.apply:
            node.apply_head_target()
            time.sleep(1.0)
            node.report()
        if args.apply_lift:
            node.apply_lift_target()
            time.sleep(1.0)
            node.report()
        if not args.apply and not args.apply_lift:
            print("\nCHECK ONLY: use --apply for pan/tilt or --apply-lift for vertical lift.")
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
