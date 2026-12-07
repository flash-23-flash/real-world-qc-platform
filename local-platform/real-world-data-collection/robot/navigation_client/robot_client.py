#!/usr/bin/env python3
"""InternNav ROS2 client: sensors -> model service -> robot trajectory."""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import requests
import yaml
from PIL import Image as PILImage, ImageDraw

import rclpy
from cv_bridge import CvBridge
from nav_msgs.msg import Odometry
from protocol.srv import ServiceSetBool, ServiceTrigger
from rclpy.node import Node
from rclpy.executors import ExternalShutdownException
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import CompressedImage, Image
from geometry_msgs.msg import PoseStamped
from std_msgs.msg import String

from reference_path import normalize_path_points, sample_reference_path
from local_target_filter import filter_local_target, map_to_base, project_base


def stamp_seconds(msg: Any) -> float:
    stamp = msg.header.stamp
    return float(stamp.sec) + float(stamp.nanosec) * 1e-9


def normalize_quaternion(values: list[float]) -> list[float]:
    q = np.asarray(values, dtype=np.float64)
    if q.shape != (4,) or not np.isfinite(q).all():
        raise ValueError(f"invalid quaternion: {values!r}")
    norm = float(np.linalg.norm(q))
    if norm < 1e-8:
        raise ValueError("zero-norm quaternion")
    return (q / norm).tolist()


def quaternion_yaw(q: list[float]) -> float:
    x, y, z, w = q
    return math.atan2(2 * (w*z + x*y), 1 - 2 * (y*y + z*z))


def finite_local_points(value: Any, limit: int = 9) -> list[list[float]]:
    points = []
    if not isinstance(value, list):
        return points
    for point in value:
        if (isinstance(point, list) and len(point) >= 2 and
                all(isinstance(v, (int, float)) and math.isfinite(v) for v in point[:2])):
            forward, left = float(point[0]), float(point[1])
            if math.hypot(forward, left) <= 3.0:
                points.append([forward, left])
        if len(points) >= limit:
            break
    return points


def finite_trajectory_scale(value: Any, default: float = 1.0) -> float:
    try:
        scale = float(value)
    except (TypeError, ValueError):
        scale = float(default)
    if not math.isfinite(scale):
        scale = float(default)
    return scale


def valid_trajectory_tracker(value: Any, default: str = "vendor") -> str:
    tracker = str(value or default).strip().lower()
    if tracker not in ("vendor", "mpc"):
        raise ValueError(f"unsupported trajectory tracker: {tracker}")
    return tracker


def scale_local_points(points: list[list[float]], scale: float) -> list[list[float]]:
    return [[float(point[0]) * scale, float(point[1]) * scale] for point in points]


def encode_rgb(array: np.ndarray) -> str:
    image = PILImage.fromarray(np.asarray(array, dtype=np.uint8), mode="RGB")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def encode_depth_mm(array: np.ndarray) -> str:
    depth = np.asarray(array)
    if np.issubdtype(depth.dtype, np.floating):
        depth = np.nan_to_num(depth, nan=0.0, posinf=0.0, neginf=0.0)
        depth = np.clip(depth * 1000.0, 0.0, 65535.0).astype(np.uint16)
    elif depth.dtype != np.uint16:
        depth = np.clip(depth, 0, 65535).astype(np.uint16)
    buffer = io.BytesIO()
    PILImage.fromarray(depth, mode="I;16").save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def match_pinhole_intrinsics(array: np.ndarray, cfg: dict[str, Any], is_depth: bool) -> np.ndarray:
    """Resample an image so output pixels follow the simulation pinhole rays."""
    source = cfg["source"]
    target = cfg["target"]
    fx_s, fy_s, cx_s, cy_s = (float(source[k]) for k in ("fx", "fy", "cx", "cy"))
    fx_t, fy_t, cx_t, cy_t = (float(target[k]) for k in ("fx", "fy", "cx", "cy"))
    # PIL affine maps output -> input coordinates.
    affine = (fx_s / fx_t, 0.0, cx_s - fx_s / fx_t * cx_t,
              0.0, fy_s / fy_t, cy_s - fy_s / fy_t * cy_t)
    image = PILImage.fromarray(np.asarray(array))
    resample = PILImage.Resampling.NEAREST if is_depth else PILImage.Resampling.BICUBIC
    transformed = image.transform(
        (int(target["width"]), int(target["height"])),
        PILImage.Transform.AFFINE, affine, resample=resample,
    )
    return np.asarray(transformed)


def source_uv_to_target(uv: list[float] | None, cfg: dict[str, Any]) -> list[float] | None:
    if uv is None:
        return None
    source, target = cfg["source"], cfg["target"]
    return [
        (float(uv[0]) - float(source["cx"])) * float(target["fx"]) / float(source["fx"])
        + float(target["cx"]),
        (float(uv[1]) - float(source["cy"])) * float(target["fy"]) / float(source["fy"])
        + float(target["cy"]),
    ]


def save_local_target_depth_debug(
    output_dir: Path, step: int, depth: np.ndarray, local_filter: dict[str, Any],
    max_depth_m: float, client_log: Path,
) -> None:
    """Save lossless depth, annotated preview and exact target-window values."""
    output_dir.mkdir(parents=True, exist_ok=True)
    source = np.asarray(depth)
    if np.issubdtype(source.dtype, np.floating):
        depth_mm = np.clip(
            np.nan_to_num(source, nan=0.0, posinf=0.0, neginf=0.0) * 1000.0,
            0.0, 65535.0,
        ).astype(np.uint16)
    else:
        depth_mm = np.clip(source, 0, 65535).astype(np.uint16)
    prefix = f"step_{step:04d}"
    PILImage.fromarray(depth_mm, mode="I;16").save(
        output_dir / f"{prefix}_depth_mm.png"
    )
    scale_mm = max(1.0, float(max_depth_m) * 1000.0)
    gray = np.clip(depth_mm.astype(np.float32) / scale_mm * 255.0, 0, 255).astype(np.uint8)
    preview = PILImage.fromarray(gray, mode="L").convert("RGB")
    draw = ImageDraw.Draw(preview)
    details: dict[str, Any] = {
        "step": step,
        "source_dtype": str(source.dtype),
        "shape": list(source.shape),
        "max_depth_m": float(max_depth_m),
        "client_log": str(client_log),
        "checks": {},
    }
    radius = 5
    for key, caption, color in (
        ("original_check", "LOCAL TARGET", "#ffcc22"),
        ("filtered_check", "FILTER LOCAL TARGET", "#22e6c7"),
    ):
        check = local_filter.get(key) or {}
        uv = check.get("depth_uv") or check.get("head_depth_uv")
        record = dict(check)
        if isinstance(uv, list) and len(uv) >= 2:
            u, v = int(round(float(uv[0]))), int(round(float(uv[1])))
            y0, y1 = max(0, v-radius), min(depth_mm.shape[0], v+radius+1)
            x0, x1 = max(0, u-radius), min(depth_mm.shape[1], u+radius+1)
            window = depth_mm[y0:y1, x0:x1]
            record["window_bounds_xyxy"] = [x0, y0, x1, y1]
            record["window_depth_mm"] = window.tolist()
            nonzero = window[window > 0]
            record["window_nonzero_count"] = int(nonzero.size)
            record["window_nonzero_min_mm"] = int(nonzero.min()) if nonzero.size else None
            record["window_nonzero_max_mm"] = int(nonzero.max()) if nonzero.size else None
            draw.rectangle((x0, y0, max(x0, x1-1), max(y0, y1-1)), outline=color, width=2)
            draw.ellipse((u-7, v-7, u+7, v+7), outline=color, width=3)
            draw.text((u+10, v-16), caption, fill=color)
        details["checks"][key] = record
    preview.save(output_dir / f"{prefix}_depth_annotated.jpg", quality=90)
    (output_dir / f"{prefix}_depth_values.json").write_text(
        json.dumps(details, ensure_ascii=False, indent=2), encoding="utf-8"
    )


@dataclass
class Frame:
    stamp: float
    value: np.ndarray


class TimedBody(io.BytesIO):
    """Record when requests has consumed the last request-body byte."""

    def __init__(self, value: bytes) -> None:
        super().__init__(value)
        self.length = len(value)
        self.finished_at: float | None = None

    def read(self, size: int = -1) -> bytes:
        chunk = super().read(size)
        if self.finished_at is None and self.tell() >= self.length:
            self.finished_at = time.monotonic()
        return chunk


class InternNavClient(Node):
    def __init__(self, config: dict[str, Any], args: argparse.Namespace) -> None:
        super().__init__(f"internnav_client_v2_{args.mode}")
        self.config = config
        self.args = args
        self.bridge = CvBridge()
        self.lock = threading.Lock()
        self.frames: dict[str, Frame] = {}
        self.frame_queues: dict[str, deque[Frame]] = {
            name: deque(maxlen=30) for name in
            ("head_rgb", "head_depth", "chassis_rgb", "chassis_depth")
        }
        self.pose: dict[str, Any] | None = None
        self.pose_frame = "odom"
        self.pose_stamp = 0.0
        self.pose_queue: deque[tuple[float, dict[str, Any], str]] = deque(maxlen=100)
        self.tracked_pose_stamp = 0.0
        self.http = requests.Session()
        self.http.trust_env = False
        self.service_url = str(config["service_url"]).rstrip("/")
        self.session_id: str | None = None
        self.model_steps = 0
        self.request_busy = False
        self.task_start_busy = False
        self.final_goal: list[float] | None = None
        self.task_active = False
        self.reference_path: list[list[float]] = []
        self.raw_path: list[list[float]] = []
        self.map_context: dict[str, Any] | None = None
        self.selected_goal: list[float] | None = None
        task_config = config.get("task", {})
        self.task_type = str(task_config.get("type", "pointnav"))
        self.goal_category = task_config.get("goal_category")
        self.trajectory_scale = finite_trajectory_scale(
            config.get("execution", {}).get("trajectory_scale", 1.0)
        )
        self.trajectory_tracker = valid_trajectory_tracker(
            config.get("execution", {}).get("trajectory_tracker", "vendor")
        )
        # 最小重发间隔（防抖）：距上次下发不足该值时，trajectory 类命令不重发，
        # 让跟踪器继续跟当前 chunk。0 = 关闭。动作/STOP 不受节流（见 should_throttle_publish）。
        self.min_republish_interval_s = max(0.0, float(
            config.get("execution", {}).get("min_republish_interval_s", 0.0)
        ))
        self.last_publish_monotonic = 0.0
        self.visited_flags: list[int] = []
        self.last_local_target_filter: dict[str, Any] | None = None
        self.pose_history: list[list[float]] = []
        self.pose_history_frame: str | None = None
        self.last_optional_debug_write = 0.0
        self.last_parsed_command: dict[str, Any] | None = None
        self.last_latency_s: float | None = None
        self.last_timing: dict[str, Any] = {}
        self.timing_samples: deque[dict[str, float]] = deque(maxlen=100)
        self.pending_execution: dict[str, Any] | None = None
        self.last_execution_timing: dict[str, Any] = {}
        self.execution_samples: deque[float] = deque(maxlen=100)
        self.task_status = "OBSERVING" if args.mode == "observe" else "RUNNING"
        self.shutdown_requested = False

        self.trajectory_publisher = self.create_publisher(
            String, "/trajectory_chunk/odom_from_start_position", 10)
        self.mpc_command_publisher = self.create_publisher(
            String, "/internnav/mpc_tracker/command", 10
        )
        self.odom_mode = self.create_client(ServiceSetBool, "/local_nav/trajchunk_by_odom")
        self.stop_client = self.create_client(ServiceTrigger, "/local_nav/stop_navigation_task")

        self.debug_dir = Path(config["debug"]["state_directory"])
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        self.task_command_path = self.debug_dir / "next_navigation_task.json"
        self.manual_override_path = self.debug_dir / "keyboard_override.json"
        self.trajectory_scale_path = self.debug_dir / "trajectory_scale.json"
        self.stop_request_path = self.debug_dir / "stop_navigation_request.json"
        self.stop_ack_path = self.debug_dir / "stop_navigation_ack.json"
        self.client_ready_path = self.debug_dir / "ros_client_ready.json"
        self.stop_request_future = None
        self.stop_request_token: str | None = None
        self.stop_request_started = 0.0
        self.stop_request_path.unlink(missing_ok=True)
        self.stop_ack_path.unlink(missing_ok=True)
        self.client_ready_path.unlink(missing_ok=True)
        self.manual_override_active = False

        log_dir = Path(config["logging"]["directory"])
        log_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        self.log_path = log_dir / f"client_{args.mode}_{timestamp}.jsonl"
        self.local_target_depth_debug_dir = (
            log_dir / f"local_target_depth_debug_{timestamp}"
        )

        topics = config["topics"]
        # The 1280x720 head RGB raw stream can outpace a Python ROS subscriber
        # and leave it processing an ever older frame.  The camera driver also
        # publishes JPEG through image_transport; use that bounded stream for
        # the model client and keep the other three native image streams.
        head_rgb_compressed = topics.get(
            "head_rgb_compressed", topics["head_rgb"].rstrip("/") + "/compressed"
        )
        self.create_subscription(
            CompressedImage, head_rgb_compressed, self.head_rgb_compressed_callback,
            qos_profile_sensor_data,
        )
        for key in ("head_depth", "chassis_rgb", "chassis_depth"):
            self.create_subscription(
                Image, topics[key], lambda msg, name=key: self.image_callback(name, msg),
                qos_profile_sensor_data,
            )
        self.create_subscription(Odometry, topics["odom"], self.odom_callback, qos_profile_sensor_data)
        self.create_subscription(
            PoseStamped, topics["tracked_pose"], self.tracked_pose_callback,
            qos_profile_sensor_data,
        )
        self.create_timer(float(config["request_period_s"]), self.timer_callback)
        self.create_timer(float(config["debug"].get("camera_refresh_s", 0.2)),
                          self.debug_timer_callback)
        if args.mode == "navigate":
            self.configure_trajectory_frame()
            self.get_logger().warning("NAVIGATE MODE: model commands are sent to the robot")
        self.get_logger().info(f"mode={args.mode} log={self.log_path}")
        ready_temporary = self.client_ready_path.with_name(
            f".{self.client_ready_path.name}.{os.getpid()}.tmp"
        )
        ready_temporary.write_text(json.dumps({
            "pid": os.getpid(),
            "mode": args.mode,
            "ready_at": time.time(),
        }), encoding="utf-8")
        os.replace(ready_temporary, self.client_ready_path)

    def configure_trajectory_frame(self) -> None:
        if not self.odom_mode.wait_for_service(timeout_sec=5.0):
            raise RuntimeError("service unavailable: /local_nav/trajchunk_by_odom")
        request = ServiceSetBool.Request()
        request.data = True
        future = self.odom_mode.call_async(request)
        rclpy.spin_until_future_complete(self, future, timeout_sec=5.0)
        response = future.result() if future.done() else None
        if response is None or not response.res:
            raise RuntimeError("failed to configure trajectory chunks in odom frame")

    def stop_navigation(self, wait: bool = False) -> None:
        """Cancel the active navigation task during STOP or normal shutdown."""
        if not rclpy.ok():
            return
        self.stop_mpc_tracker("navigation_stop")
        if not self.stop_client.wait_for_service(timeout_sec=1.0):
            self.get_logger().warning("stop navigation service unavailable")
            return
        future = self.stop_client.call_async(ServiceTrigger.Request())
        if wait and rclpy.ok():
            rclpy.spin_until_future_complete(self, future, timeout_sec=2.0)

    def finish_task(self, status: str, event: str, details: dict[str, Any]) -> None:
        """Stop the current chunk but keep this ROS client ready for another task."""
        self.task_status = status
        self.write_log(event, details)
        self.stop_navigation()
        self.final_goal = None
        self.task_active = False
        self.pending_execution = None
        self.request_busy = False

    def _write_stop_ack(self, payload: dict[str, Any]) -> None:
        temporary = self.stop_ack_path.with_name(f".{self.stop_ack_path.name}.tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(temporary, self.stop_ack_path)

    def _stop_request_done(self, future) -> None:
        token = self.stop_request_token
        latency_s = time.monotonic() - self.stop_request_started
        success = False
        detail = "stop service returned no response"
        try:
            response = future.result()
            if response is not None:
                success = bool(response.success)
                detail = str(response.message)
        except Exception as exc:
            detail = repr(exc)
        self.task_status = "STOPPED" if success else "STOP_ERROR"
        self.final_goal = None
        self.task_active = False
        self.pending_execution = None
        self.write_log("dashboard_stop_ack", {
            "token": token, "success": success, "detail": detail,
            "service_latency_s": latency_s,
        })
        self._write_stop_ack({
            "token": token,
            "success": success,
            "detail": detail,
            "service_latency_s": latency_s,
            "acknowledged_at": time.time(),
        })
        self.stop_request_future = None
        self.stop_request_token = None

    def consume_stop_request(self) -> None:
        """Use this process's persistent ROS client for low-latency dashboard STOP."""
        if self.stop_request_future is not None:
            return
        try:
            request = json.loads(self.stop_request_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            self.get_logger().error(f"invalid dashboard stop request: {exc}")
            self.stop_request_path.unlink(missing_ok=True)
            return
        self.stop_request_path.unlink(missing_ok=True)
        token = str(request.get("token") or "")
        if not token:
            return
        # Prevent an in-flight model response from publishing another chunk while
        # the stop service call is being acknowledged.
        self.shutdown_requested = True
        self.task_status = "STOPPING"
        if not self.stop_client.service_is_ready() and not self.stop_client.wait_for_service(
            timeout_sec=0.05
        ):
            self._write_stop_ack({
                "token": token,
                "success": False,
                "detail": "stop navigation service unavailable",
                "service_latency_s": 0.0,
                "acknowledged_at": time.time(),
            })
            return
        self.stop_request_token = token
        self.stop_request_started = time.monotonic()
        self.stop_request_future = self.stop_client.call_async(ServiceTrigger.Request())
        self.stop_request_future.add_done_callback(self._stop_request_done)

    def consume_next_task(self) -> None:
        """Load a task submitted by the dashboard into this long-lived client."""
        if self.args.mode != "navigate" or self.task_active or self.task_start_busy:
            return
        try:
            command = json.loads(self.task_command_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            self.get_logger().error(f"invalid next task command: {exc}")
            return
        self.task_command_path.unlink(missing_ok=True)
        try:
            raw_path = command["reference_path"]
            self.task_type = str(command.get("task_type") or "pointnav")
            sampling = self.config["reference_path"]
            path = [] if self.task_type == "objectnav" else (
                normalize_path_points(raw_path) if command.get("presampled", False) else (
                    sample_reference_path(
                        raw_path, sampling["sampling_mode"], sampling["fixed_count"],
                        sampling["spacing_m"],
                    )
                )
            )
            self.reference_path = path
            self.raw_path = [] if self.task_type == "objectnav" else normalize_path_points(
                command.get("raw_path") or raw_path
            )
            self.map_context = None if self.task_type == "objectnav" else command.get("map_context")
            self.selected_goal = None if self.task_type == "objectnav" else (
                command.get("selected_goal") or path[-1]
            )
            self.goal_category = command.get("goal_category")
            self.service_url = str(command.get("service_url") or self.config["service_url"]).rstrip("/")
            self.trajectory_scale = finite_trajectory_scale(
                command.get("trajectory_scale"),
                self.config.get("execution", {}).get("trajectory_scale", 1.0),
            )
            self.trajectory_tracker = valid_trajectory_tracker(
                command.get("trajectory_tracker"),
                self.config.get("execution", {}).get("trajectory_tracker", "vendor"),
            )
            self.visited_flags = [0] * len(path)
            self.last_local_target_filter = None
            self.model_steps = 0
            self.pose_history = []
            self.pose_history_frame = None
            self.last_parsed_command = None
            self.last_timing = {}
            self.pending_execution = None
            self.task_status = "STARTING"
            self.task_active = True
            self.task_start_busy = True
            threading.Thread(
                target=self.start_next_task,
                args=(path, command.get("task_id", "-")),
                daemon=True,
            ).start()
        except Exception as exc:
            self.task_status = "ERROR"
            self.write_log("task_start_error", {"error": repr(exc)})
            self.get_logger().error(f"failed to start next task: {exc}")

    def start_next_task(self, path: list[list[float]], task_id: Any) -> None:
        try:
            self.init_session(path)
            self.task_status = "RUNNING"
            self.get_logger().info(f"accepted next navigation task id={task_id}")
        except Exception as exc:
            self.task_status = "ERROR"
            self.session_id = None
            self.final_goal = None
            self.task_active = False
            self.write_log("task_start_error", {"error": repr(exc)})
            self.get_logger().error(f"failed to start next task: {exc}")
        finally:
            self.task_start_busy = False

    def refresh_manual_override(self) -> bool:
        """Cancel current tracking on takeover, while keeping inference alive."""
        active = self.manual_override_path.exists()
        if active == self.manual_override_active:
            return active
        self.manual_override_active = active
        if active:
            interrupted = None
            with self.lock:
                if self.pending_execution is not None:
                    previous = self.pending_execution
                    interrupted = {
                        **previous,
                        "status": "interrupted_by_keyboard_override",
                        "trajectory_execution_s": (
                            time.monotonic() - previous["started_monotonic"]
                        ),
                        "completed_at": time.time(),
                    }
                    self.pending_execution = None
            if interrupted is not None:
                self.record_execution_event(interrupted)
            self.stop_navigation()
            event = "keyboard_override_started"
            self.get_logger().warning(
                "keyboard override active: inference continues, trajectory dispatch paused"
            )
        else:
            event = "keyboard_override_released"
            self.get_logger().info(
                "keyboard override released: next fresh model command will be dispatched"
            )
        self.write_log(event, {"model_steps": self.model_steps})
        return active

    def consume_trajectory_scale(self) -> None:
        try:
            command = json.loads(self.trajectory_scale_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            self.get_logger().warning(f"invalid trajectory scale command: {exc}")
            return
        scale = finite_trajectory_scale(
            command.get("trajectory_scale"),
            self.config.get("execution", {}).get("trajectory_scale", 1.0),
        )
        if scale == self.trajectory_scale:
            return
        old_scale = self.trajectory_scale
        self.trajectory_scale = scale
        self.write_log("trajectory_scale_updated", {
            "old_trajectory_scale": old_scale,
            "trajectory_scale": self.trajectory_scale,
        })
        self.get_logger().info(f"trajectory_scale={self.trajectory_scale}")

    def local_to_ego_poses(self, local_points: list[list[float]]) -> list[list[float]]:
        points = [p for p in local_points if math.hypot(p[0], p[1]) >= 0.02]
        if not points:
            return []
        points = [[0.0, 0.0], *points]
        poses = []
        for index, point in enumerate(points):
            if index + 1 < len(points):
                nxt = points[index + 1]
                yaw = math.atan2(nxt[1]-point[1], nxt[0]-point[0])
            else:
                yaw = poses[-1][2] if poses else 0.0
            poses.append([point[0], point[1], yaw])
        return poses

    def action_to_ego_poses(self, action: int) -> list[list[float]]:
        settings = self.config["execution"]
        if action == 1:
            distance = float(settings["forward_step_m"])
            return [[0.0, 0.0, 0.0], [distance, 0.0, 0.0]]
        if action in (2, 3):
            delta = math.radians(float(settings["turn_step_deg"])) * (1 if action == 2 else -1)
            return [[0.0, 0.0, 0.0], [0.0, 0.0, delta]]
        return []

    def record_execution_event(self, event: dict[str, Any]) -> None:
        with self.lock:
            self.last_execution_timing = event
            if event.get("status") == "reached":
                self.execution_samples.append(float(event["trajectory_execution_s"]))
        self.write_log("trajectory_execution", event)

    def execution_event_for_pose(
        self, pose: dict[str, Any], pose_frame: str
    ) -> dict[str, Any] | None:
        """Complete a published Ego chunk when its final pose is observed."""
        pending = self.pending_execution
        if pending is None or pending["pose_frame"] != pose_frame:
            return None
        x, y = pose["position"][:2]
        tx, ty = pending["target_position"]
        position_error = math.hypot(float(x) - tx, float(y) - ty)
        yaw_error = abs(math.atan2(
            math.sin(quaternion_yaw(pose["rotation"]) - pending["target_yaw"]),
            math.cos(quaternion_yaw(pose["rotation"]) - pending["target_yaw"]),
        ))
        settings = self.config["execution"]
        position_tolerance = float(settings.get("trajectory_position_tolerance_m", 0.15))
        yaw_tolerance = math.radians(float(settings.get("trajectory_yaw_tolerance_deg", 10.0)))
        if position_error > position_tolerance or yaw_error > yaw_tolerance:
            return None
        self.pending_execution = None
        return {
            **pending,
            "status": "reached",
            "trajectory_execution_s": time.monotonic() - pending["started_monotonic"],
            "position_error_m": position_error,
            "yaw_error_deg": math.degrees(yaw_error),
            "completed_at": time.time(),
        }

    def publish_trajectory(
        self, poses: list[list[float]], pose: dict[str, Any], pose_frame: str,
        command_type: str,
    ) -> dict[str, float]:
        if len(poses) < 2:
            raise ValueError("trajectory chunk requires at least two poses")
        dispatch_started = time.monotonic()
        now = self.get_clock().now().to_msg()
        if self.trajectory_tracker == "mpc":
            payload = {
                "type": "track",
                "command_id": f"{self.session_id or 'session'}:{self.model_steps}",
                "timestamp": {"sec": now.sec, "nanosec": now.nanosec},
                "poses": poses,
            }
            message = String()
            message.data = json.dumps(payload, separators=(",", ":"))
            self.mpc_command_publisher.publish(message)
        else:
            self.stop_mpc_tracker("vendor_tracker_selected")
            payload = {"timestamp": {"sec": now.sec, "nanosec": now.nanosec},
                       "chunk_id": 0, "poses": poses}
            message = String()
            message.data = json.dumps(payload, separators=(",", ":"))
            self.trajectory_publisher.publish(message)
        dispatch_s = time.monotonic() - dispatch_started

        base_yaw = quaternion_yaw(pose["rotation"])
        forward, left, local_yaw = poses[-1]
        target = [
            float(pose["position"][0]) + math.cos(base_yaw) * forward - math.sin(base_yaw) * left,
            float(pose["position"][1]) + math.sin(base_yaw) * forward + math.cos(base_yaw) * left,
        ]
        pending = {
            "command_type": command_type,
            "pose_frame": pose_frame,
            "target_position": target,
            "target_yaw": base_yaw + local_yaw,
            "path_length_m": float(sum(
                math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(poses, poses[1:])
            )),
            "started_at": time.time(),
            "started_monotonic": time.monotonic(),
        }
        interrupted = None
        with self.lock:
            if self.pending_execution is not None:
                previous = self.pending_execution
                interrupted = {
                    **previous,
                    "status": "interrupted_by_next_chunk",
                    "trajectory_execution_s": time.monotonic() - previous["started_monotonic"],
                    "completed_at": time.time(),
                }
            self.pending_execution = pending
        if interrupted is not None:
            self.record_execution_event(interrupted)
        self.get_logger().info(
            f"published Ego trajectory tracker={self.trajectory_tracker} poses={len(poses)}"
        )
        return {"trajectory_dispatch_s": dispatch_s}

    def stop_mpc_tracker(self, reason: str) -> None:
        message = String()
        message.data = json.dumps({"type": "stop", "reason": reason}, separators=(",", ":"))
        self.mpc_command_publisher.publish(message)

    def should_throttle_publish(self, command: dict[str, Any]) -> bool:
        """Republish throttle: hold the current chunk instead of re-publishing.

        Only continuous `trajectory` chunks are throttled — discrete actions and
        STOP must dispatch immediately, and plan_goal targets a one-shot planner.
        Returns True when this step's trajectory should be skipped (kept tracking
        the previously published chunk).
        """
        if self.min_republish_interval_s <= 0.0:
            return False
        if command.get("command_type") != "trajectory":
            return False
        return (time.monotonic() - self.last_publish_monotonic) < self.min_republish_interval_s

    def execute_command(
        self, command: dict[str, Any], pose: dict[str, Any], pose_frame: str
    ) -> dict[str, float]:
        kind = command.get("command_type")
        if kind == "trajectory":
            poses = self.local_to_ego_poses(finite_local_points(command.get("trajectory")))
        elif kind == "plan_goal":
            poses = self.local_to_ego_poses(
                finite_local_points([command.get("plan_goal")], limit=1))
        elif kind == "action_sequence":
            actions = command.get("actions") or []
            if actions and int(actions[0]) == 0:
                self.finish_task("MODEL_STOP", "task_model_stop", {})
                self.get_logger().info("model returned STOP")
                return {"trajectory_dispatch_s": 0.0}
            poses = self.action_to_ego_poses(int(actions[0])) if actions else []
        else:
            raise ValueError(f"unsupported command type: {kind}")
        if not poses:
            raise ValueError(f"empty command: {kind}")
        return self.publish_trajectory(poses, pose, pose_frame, str(kind))

    def write_log(self, event: str, payload: dict[str, Any]) -> None:
        row = {"timestamp": time.time(), "event": event, **payload}
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")

    def write_debug_state(
        self, state: dict[str, Any], frames: dict[str, Frame], include_optional: bool
    ) -> None:
        """Publish files consumed by the dashboard; this never touches ROS control."""
        rgb_names = ("chassis_rgb", "head_rgb") if include_optional else ("chassis_rgb",)
        for name in rgb_names:
            image = PILImage.fromarray(np.asarray(frames[name].value, dtype=np.uint8), mode="RGB")
            if self.last_local_target_filter is not None:
                draw = ImageDraw.Draw(image)
                projections = self.last_local_target_filter.get("projections") or {}
                camera_key = "head_rgb_uv" if name == "head_rgb" else "chassis_rgb_uv"
                markers = (
                    ("original", "LOCAL TARGET", "#ffcc22"),
                    ("filtered", "FILTER LOCAL TARGET", "#22e6c7"),
                )
                if name == "chassis_rgb" and self.reference_path:
                    target_base = map_to_base(self.reference_path[-1], state["pose"])
                    target_uv = project_base(
                        target_base, self.config["local_target_filter"]["chassis_rgb"]
                    )[0]
                    projections = {"final": {camera_key: target_uv}}
                    markers = (("final", "LOCAL TARGET", "#ffcc22"),)
                for label, caption, color in markers:
                    uv = (projections.get(label) or {}).get(camera_key)
                    if isinstance(uv, list) and len(uv) >= 2:
                        x, y = float(uv[0]), float(uv[1])
                        radius = 10
                        draw.ellipse((x-radius, y-radius, x+radius, y+radius), outline=color, width=4)
                        draw.line((x-radius-5, y, x+radius+5, y), fill=color, width=3)
                        draw.line((x, y-radius-5, x, y+radius+5), fill=color, width=3)
                        draw.text((x+14, y-18), caption, fill=color)
            temp = self.debug_dir / f".{name}.jpg.tmp"
            image.save(temp, format="JPEG", quality=80)
            os.replace(temp, self.debug_dir / f"{name}.jpg")
        for name in (("head_depth", "chassis_depth") if include_optional else ()):
            depth = np.asarray(frames[name].value, dtype=np.float32)
            valid = np.isfinite(depth) & (depth > 0)
            upper = float(np.percentile(depth[valid], 95)) if valid.any() else 1.0
            gray = np.clip(depth / max(upper, 1e-6) * 255.0, 0, 255).astype(np.uint8)
            temp = self.debug_dir / f".{name}.jpg.tmp"
            PILImage.fromarray(gray, mode="L").save(temp, format="JPEG", quality=85)
            os.replace(temp, self.debug_dir / f"{name}.jpg")
        temp_state = self.debug_dir / ".latest_state.json.tmp"
        temp_state.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(temp_state, self.debug_dir / "latest_state.json")

    def update_pose_history(self, pose: dict[str, Any], pose_frame: str) -> None:
        if pose_frame != self.pose_history_frame:
            self.pose_history = []
            self.pose_history_frame = pose_frame
        item = [float(pose["position"][0]), float(pose["position"][1]),
                quaternion_yaw(pose["rotation"])]
        if not self.pose_history or math.dist(self.pose_history[-1][:2], item[:2]) >= 0.02:
            self.pose_history.append(item)
            self.pose_history = self.pose_history[-5000:]

    def average_timings(self) -> dict[str, float]:
        keys = sorted({key for item in self.timing_samples for key in item})
        result = {}
        for key in keys:
            values = [float(item[key]) for item in self.timing_samples if key in item]
            if values:
                result[key] = sum(values) / len(values)
        if self.execution_samples:
            result["trajectory_execution_s"] = (
                sum(self.execution_samples) / len(self.execution_samples)
            )
        return result

    def debug_timer_callback(self) -> None:
        self.consume_stop_request()
        self.consume_trajectory_scale()
        snapshot = self.sensor_snapshot()
        if snapshot is None:
            # Keep localization visible even when one camera stream is missing.
            # Image files remain at their last good frame, but the dashboard pose
            # must not be coupled to four-camera synchronization.
            with self.lock:
                pose = dict(self.pose) if self.pose is not None else None
                pose_stamp = self.pose_stamp
                pose_frame = self.pose_frame
            if pose is not None:
                self.update_pose_history(pose, pose_frame)
                state_path = self.debug_dir / "latest_state.json"
                try:
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    state = {}
                state.update({
                    "updated_at": time.time(),
                    "mode": self.args.mode,
                    "task_status": self.task_status,
                    "pose_frame": pose_frame,
                    "pose_stamp": pose_stamp,
                    "pose": pose,
                    "pose_history": self.pose_history,
                    "camera_streams_ready": False,
                })
                temp_state = self.debug_dir / ".latest_state.json.tmp"
                temp_state.write_text(
                    json.dumps(state, ensure_ascii=False), encoding="utf-8"
                )
                os.replace(temp_state, state_path)
            return
        frames, pose, pose_stamp, pose_frame = snapshot
        stamps = [frame.stamp for frame in frames.values()] + [pose_stamp]
        skew = max(stamps) - min(stamps)
        self.update_pose_history(pose, pose_frame)
        goal_distance = None
        if self.final_goal is not None:
            goal_distance = math.hypot(
                pose["position"][0] - self.final_goal[0],
                pose["position"][1] - self.final_goal[1],
            )
        now = time.monotonic()
        optional_period = float(self.config["debug"].get("optional_camera_refresh_s", 1.0))
        include_optional = now - self.last_optional_debug_write >= optional_period
        if include_optional:
            self.last_optional_debug_write = now
        self.write_debug_state({
            "updated_at": time.time(), "mode": self.args.mode,
            "task_status": self.task_status, "pose_frame": pose_frame,
            "camera_streams_ready": True,
            "session_id": self.session_id, "step": self.model_steps,
            "latency_s": self.last_latency_s, "sensor_skew_s": skew,
            "sensor_stamps": {name: frame.stamp for name, frame in frames.items()},
            "pose_stamp": pose_stamp,
            "pose": pose, "reference_path": self.reference_path,
            "raw_path": self.raw_path,
            "selected_goal": self.selected_goal,
            "map_context": ({k: v for k, v in self.map_context.items() if k != "image_png_base64"}
                            if isinstance(self.map_context, dict) else None),
            "visited_flags": self.visited_flags,
            "local_target_filter": self.last_local_target_filter,
            "trajectory_scale": self.trajectory_scale,
            "trajectory_tracker": self.trajectory_tracker,
            "pose_history": self.pose_history,
            "parsed_command": self.last_parsed_command,
            "manual_override_active": self.manual_override_active,
            "timing": {
                "last": self.last_timing,
                "average": self.average_timings(),
                "samples": len(self.timing_samples),
                "trajectory_execution_last": {
                    key: value for key, value in self.last_execution_timing.items()
                    if key != "started_monotonic"
                },
                "trajectory_execution_samples": len(self.execution_samples),
            },
            "goal_distance_m": goal_distance,
            "success_distance_m": float(self.config["limits"]["success_distance_m"]),
            "max_model_steps": int(self.config["limits"]["max_model_steps"]),
        }, frames, include_optional)

    def image_callback(self, name: str, msg: Image) -> None:
        try:
            desired = "rgb8" if name.endswith("rgb") else "passthrough"
            array = self.bridge.imgmsg_to_cv2(msg, desired_encoding=desired)
            with self.lock:
                frame = Frame(stamp_seconds(msg), np.asarray(array).copy())
                self.frames[name] = frame
                self.frame_queues[name].append(frame)
        except Exception as exc:
            self.get_logger().error(f"decode {name} failed: {exc}")

    def head_rgb_compressed_callback(self, msg: CompressedImage) -> None:
        try:
            array = self.bridge.compressed_imgmsg_to_cv2(msg, desired_encoding="rgb8")
            with self.lock:
                frame = Frame(stamp_seconds(msg), np.asarray(array).copy())
                self.frames["head_rgb"] = frame
                self.frame_queues["head_rgb"].append(frame)
        except Exception as exc:
            self.get_logger().error(f"decode head_rgb compressed failed: {exc}")

    def odom_callback(self, msg: Odometry) -> None:
        p, q = msg.pose.pose.position, msg.pose.pose.orientation
        try:
            rotation = normalize_quaternion([q.x, q.y, q.z, q.w])
        except ValueError as exc:
            self.get_logger().error(f"invalid odometry quaternion: {exc}")
            return
        execution_event = None
        with self.lock:
            stamp = stamp_seconds(msg)
            odom_pose = {"position": [p.x, p.y, p.z], "rotation": rotation}
            # A fresh localized map pose has priority over odometry.
            max_age = float(self.config["localization"]["tracked_pose_max_age_s"])
            if stamp - self.tracked_pose_stamp <= max_age:
                return
            self.pose = odom_pose
            self.pose_frame = "odom"
            self.pose_stamp = stamp
            self.pose_queue.append((stamp, self.pose, self.pose_frame))
            execution_event = self.execution_event_for_pose(self.pose, self.pose_frame)
        if execution_event is not None:
            self.record_execution_event(execution_event)

    def tracked_pose_callback(self, msg: PoseStamped) -> None:
        p, q = msg.pose.position, msg.pose.orientation
        try:
            rotation = normalize_quaternion([q.x, q.y, q.z, q.w])
        except ValueError as exc:
            self.get_logger().error(f"invalid tracked-pose quaternion: {exc}")
            return
        stamp = stamp_seconds(msg)
        execution_event = None
        with self.lock:
            self.pose = {"position": [p.x, p.y, p.z], "rotation": rotation}
            self.pose_frame = "map"
            self.pose_stamp = stamp
            self.tracked_pose_stamp = stamp
            self.pose_queue.append((stamp, self.pose, self.pose_frame))
            execution_event = self.execution_event_for_pose(self.pose, self.pose_frame)
        if execution_event is not None:
            self.record_execution_event(execution_event)

    def sensor_snapshot(
        self,
    ) -> tuple[dict[str, Frame], dict[str, Any], float, str] | None:
        with self.lock:
            if not self.pose_queue or any(not queue for queue in self.frame_queues.values()):
                return None
            queues = {name: list(queue) for name, queue in self.frame_queues.items()}
            poses = list(self.pose_queue)
        # Prefer the newest combination that is already within the synchronization
        # tolerance. Choosing only the smallest skew can keep returning an older,
        # perfectly aligned group and make the dashboard appear delayed.
        anchors = [item.stamp for queue in queues.values() for item in queue]
        newest = max(anchors)
        anchors = sorted(
            {stamp for stamp in anchors if stamp >= newest - 0.5}, reverse=True
        )
        best: tuple[float, dict[str, Frame], dict[str, Any], float, str] | None = None
        tolerance = float(self.config["sync_tolerance_s"])
        for anchor in anchors:
            selected = {name: min(queue, key=lambda item: abs(item.stamp - anchor))
                        for name, queue in queues.items()}
            pose_stamp, pose, pose_frame = min(poses, key=lambda item: abs(item[0] - anchor))
            stamps = [item.stamp for item in selected.values()] + [pose_stamp]
            skew = max(stamps) - min(stamps)
            if skew <= tolerance:
                return selected, dict(pose), pose_stamp, pose_frame
            if best is None or skew < best[0]:
                best = (skew, selected, pose, pose_stamp, pose_frame)
        assert best is not None
        return best[1], dict(best[2]), best[3], best[4]

    def timer_callback(self) -> None:
        if self.shutdown_requested:
            return
        self.consume_next_task()
        self.refresh_manual_override()
        if self.args.mode == "navigate" and not self.task_active:
            return
        snapshot = self.sensor_snapshot()
        if snapshot is None:
            self.get_logger().info("waiting for four camera topics and odometry", throttle_duration_sec=5.0)
            return
        frames, pose, pose_stamp, pose_frame = snapshot
        stamps = [frame.stamp for frame in frames.values()] + [pose_stamp]
        skew = max(stamps) - min(stamps)
        if skew > float(self.config["sync_tolerance_s"]):
            self.get_logger().warning(f"sensor skew {skew:.3f}s exceeds tolerance", throttle_duration_sec=5.0)
            return
        if self.args.mode == "observe":
            shapes = {key: list(frame.value.shape) for key, frame in frames.items()}
            self.get_logger().info(f"sensors ready skew={skew:.3f}s shapes={shapes}", throttle_duration_sec=5.0)
            return
        if self.args.mode != "navigate" or self.request_busy:
            return
        if self.task_type == "pointnav" and self.final_goal is not None:
            distance = math.hypot(
                pose["position"][0] - self.final_goal[0], pose["position"][1] - self.final_goal[1]
            )
            if distance <= float(self.config["limits"]["success_distance_m"]):
                self.get_logger().info(f"SUCCESS: final goal distance={distance:.3f}m")
                self.finish_task("SUCCESS", "task_success", {"distance_m": distance})
                return
        if self.model_steps >= int(self.config["limits"]["max_model_steps"]):
            self.get_logger().error("FAILED: MAX_STEPS_TIMEOUT")
            self.finish_task("TIMEOUT", "task_failed", {"reason": "MAX_STEPS_TIMEOUT"})
            return
        self.request_busy = True
        threading.Thread(
            target=self.navigate_once,
            args=(frames, pose, skew, pose_frame), daemon=True,
        ).start()

    def init_session(self, reference_path: list[list[float]]) -> None:
        task = self.config["task"]
        payload = {
            "reference_path": reference_path,
            "task_type": self.task_type,
            "goal_category": self.goal_category,
            "task_instruction": (
                f"ObjectNav: {self.goal_category}"
                if self.task_type == "objectnav"
                else task.get("instruction", "PointNav")
            ),
            "reference_path_source": "robot_client_v2",
            "session_id": f"ex001-{uuid.uuid4()}",
            "raw_path": self.raw_path or reference_path,
            "selected_goal": (
                None if self.task_type == "objectnav"
                else self.selected_goal or reference_path[-1]
            ),
            "map_context": self.map_context,
        }
        response = self.http.post(
            self.service_url + "/api/init_session",
            json=payload,
            timeout=float(self.config.get("init_session_timeout_s", self.config["request_timeout_s"])),
        )
        response.raise_for_status()
        result = response.json()
        self.session_id = result["session_id"]
        self.final_goal = reference_path[-1] if self.task_type == "pointnav" else None
        self.task_active = True
        self.write_log("init_session", {
            "request": payload,
            "response": result,
            "trajectory_scale": self.trajectory_scale,
            "trajectory_tracker": self.trajectory_tracker,
        })
        self.get_logger().info(
            f"session ready: {self.session_id}, reference_points={len(reference_path)}, "
            f"trajectory_scale={self.trajectory_scale}, tracker={self.trajectory_tracker}"
        )

    def navigate_once(
        self, frames: dict[str, Frame], pose: dict[str, Any], skew: float, pose_frame: str
    ) -> None:
        try:
            step_started = time.monotonic()
            preprocess_started = time.monotonic()
            preprocess = self.config.get("camera_preprocess", {})
            values = {
                name: match_pinhole_intrinsics(frame.value, preprocess[name], name.endswith("depth"))
                if preprocess.get("enabled", False) and name in preprocess else frame.value
                for name, frame in frames.items()
            }
            preprocess_s = time.monotonic() - preprocess_started
            filter_cfg = self.config.get("local_target_filter") or {}
            local_filter = None
            if (
                self.task_type == "pointnav"
                and self.reference_path
                and filter_cfg.get("enabled", False)
                and pose_frame == "map"
            ):
                local_filter = filter_local_target(
                    self.reference_path,
                    self.raw_path or self.reference_path,
                    self.visited_flags or [0] * len(self.reference_path),
                    pose,
                    np.asarray(frames["chassis_depth"].value),
                    filter_cfg,
                )
                depth_check = local_filter.get("original_check") or {}
                depth_log = {
                    "expected_depth_m": depth_check.get("expected_depth_m"),
                    "observed_depth_m": depth_check.get("observed_depth_m"),
                    "delta_m": depth_check.get("delta_m"),
                    "threshold_m": local_filter.get("threshold_m"),
                    "state": depth_check.get("state"),
                    "depth_uv": depth_check.get("head_depth_uv"),
                    "valid_pixels": depth_check.get("valid_pixels"),
                }
                self.write_log("local_target_depth_check", depth_log)
                self.get_logger().info(
                    "local target depth: expected=%s m observed=%s m delta=%s m "
                    "threshold=%s m state=%s"
                    % (
                        depth_log["expected_depth_m"], depth_log["observed_depth_m"],
                        depth_log["delta_m"], depth_log["threshold_m"], depth_log["state"],
                    )
                )
                if self.config.get("logging", {}).get(
                    "save_local_target_depth_debug", True
                ):
                    save_local_target_depth_debug(
                        self.local_target_depth_debug_dir,
                        self.model_steps + 1,
                        frames["chassis_depth"].value,
                        local_filter,
                        float(filter_cfg.get("max_depth_m", 2.5)),
                        self.log_path,
                    )
                for projection in (local_filter.get("projections") or {}).values():
                    projection["head_rgb_model_uv"] = source_uv_to_target(
                        projection.get("head_rgb_uv"), preprocess.get("head_rgb", {})
                    )
                    projection["chassis_rgb_model_uv"] = source_uv_to_target(
                        projection.get("chassis_rgb_uv"), preprocess.get("chassis_rgb", {})
                    )
                self.last_local_target_filter = local_filter
            encode_started = time.monotonic()
            payload = {
                "session_id": self.session_id,
                "current_pose": pose,
                "rgb_base64": encode_rgb(values["head_rgb"]),
                "depth_base64": encode_depth_mm(values["head_depth"]),
                "bev_rgb_base64": encode_rgb(values["chassis_rgb"]),
                "bev_depth_base64": encode_depth_mm(values["chassis_depth"]),
                "map_base64": None,
                "local_target_filter": local_filter,
            }
            payload_json = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            encode_s = time.monotonic() - encode_started
            body = TimedBody(payload_json)
            request_started = time.monotonic()
            request_started_at = time.time()
            response = self.http.post(
                self.service_url + "/api/navigate",
                data=body, headers={"Content-Type": "application/json"}, stream=True,
                timeout=float(self.config["request_timeout_s"]),
            )
            headers_received = time.monotonic()
            response_content = response.content
            response_received = time.monotonic()
            response_received_at = time.time()
            response.raise_for_status()
            result = json.loads(response_content)
            self.model_steps += 1
            metadata = result.get("metadata") or {}
            if isinstance(result.get("visited_flags"), list):
                self.visited_flags = [int(value) for value in result["visited_flags"]]
            command_type = metadata.get("command_type", "trajectory")
            raw_model_trajectory = (
                finite_local_points(result.get("trajectory"))
                if command_type == "trajectory" else None
            )
            scaled_trajectory = (
                scale_local_points(raw_model_trajectory, self.trajectory_scale)
                if raw_model_trajectory is not None else None
            )
            parsed = {
                "command_type": command_type,
                "trajectory": scaled_trajectory,
                "raw_model_trajectory": raw_model_trajectory,
                "trajectory_scale": self.trajectory_scale,
                "trajectory_tracker": self.trajectory_tracker,
                "plan_goal": metadata.get("plan_goal") if command_type == "plan_goal" else None,
                "actions": metadata.get("actions") if command_type == "action_sequence" else None,
                "pixel_goal": metadata.get("pixel_goal"),
                "mode": metadata.get("mode"),
                "local_target_filter": local_filter,
            }
            # Recheck the atomic flag after the HTTP request: keyboard takeover
            # may have started while inference was in flight.
            execution_suppressed = (
                self.shutdown_requested
                or self.manual_override_active
                or self.manual_override_path.exists()
            )
            parsed["execution_suppressed"] = execution_suppressed
            # 重发节流：距上次下发不足间隔时跳过本步 trajectory，继续跟当前 chunk。
            throttled = (not execution_suppressed) and self.should_throttle_publish(parsed)
            parsed["throttled"] = throttled
            republish_interval_s = None
            if execution_suppressed or throttled:
                dispatch_timing = {"trajectory_dispatch_s": 0.0}
            else:
                prev_publish = self.last_publish_monotonic
                dispatch_timing = self.execute_command(parsed, pose, pose_frame)
                self.last_publish_monotonic = time.monotonic()
                # 两次「实际下发」之间的间隔——衡量节流/重规划真实频率（tracker 无关）。
                if prev_publish > 0.0:
                    republish_interval_s = self.last_publish_monotonic - prev_publish
                    self.get_logger().info(
                        f"[republish] interval since last dispatch = {republish_interval_s:.3f}s "
                        f"cmd={parsed.get('command_type')} throttle_min={self.min_republish_interval_s:.2f}s"
                    )
                    self.write_log("republish_interval", {
                        "step": self.model_steps,
                        "republish_interval_s": republish_interval_s,
                        "republish_hz": (1.0 / republish_interval_s) if republish_interval_s > 0 else None,
                        "command_type": parsed.get("command_type"),
                        "throttle_min_interval_s": self.min_republish_interval_s,
                    })
            latency_s = time.monotonic() - step_started
            http_roundtrip_s = response_received - request_started
            server_timing = result.get("timing") or {}
            server_total_s = float(server_timing.get("server_total_s", 0.0))
            timing: dict[str, Any] = {
                "preprocess_s": preprocess_s,
                "encode_s": encode_s,
                "request_bytes": len(payload_json),
                "upload_send_s": max(
                    0.0, (body.finished_at or headers_received) - request_started
                ),
                "time_to_first_byte_s": headers_received - request_started,
                "download_s": response_received - headers_received,
                "response_bytes": len(response_content),
                "http_roundtrip_s": http_roundtrip_s,
                "communication_overhead_s": max(0.0, http_roundtrip_s - server_total_s),
                "server_decode_s": float(server_timing.get("request_decode_s", 0.0)),
                "server_total_s": server_total_s,
                "model_inference_s": float(server_timing.get(
                    "model_inference_s", metadata.get("timing", {}).get("model_inference_s", 0.0)
                )),
                "visual_tower_s": float(server_timing.get("visual_tower_s", 0.0)),
                "llm_s": float(server_timing.get("llm_s", 0.0)),
                "system1_or_backproject_s": float(
                    server_timing.get("system1_or_backproject_s", 0.0)
                ),
                "end_to_end_s": latency_s,
                **({"republish_interval_s": republish_interval_s}
                   if republish_interval_s is not None else {}),
                **dispatch_timing,
            }
            # These two fields are useful only when robot and model server clocks
            # are synchronised. Keep them as estimates and reject impossible values.
            upload_estimate = server_timing.get("request_received_at")
            if upload_estimate is not None:
                upload_estimate = float(upload_estimate) - request_started_at
                if -0.05 <= upload_estimate <= http_roundtrip_s + 0.5:
                    timing["upload_estimate_s"] = max(0.0, upload_estimate)
            download_estimate = server_timing.get("response_ready_at")
            if download_estimate is not None:
                download_estimate = response_received_at - float(download_estimate)
                if -0.05 <= download_estimate <= http_roundtrip_s + 0.5:
                    timing["download_estimate_s"] = max(0.0, download_estimate)
            self.last_parsed_command = parsed
            self.last_latency_s = latency_s
            self.last_timing = timing
            self.timing_samples.append({
                key: float(value) for key, value in timing.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            })
            self.write_log("navigate", {
                "step": self.model_steps, "latency_s": latency_s,
                "sensor_skew_s": skew, "pose": pose, "parsed_command": parsed,
                "timing": timing, "response": result,
                "local_target_filter": local_filter,
            })
            action = (
                "previewed" if execution_suppressed
                else "throttled" if throttled
                else "executed"
            )
            self.get_logger().info(f"{action} command: {parsed}")
        except Exception as exc:
            self.get_logger().error(f"navigate failed: {exc}")
            self.finish_task("ERROR", "navigate_error", {"error": repr(exc)})
        finally:
            self.request_busy = False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--mode", choices=("health", "observe", "navigate"), default="observe")
    parser.add_argument("--reference-path-json", default="")
    parser.add_argument("--reference-path-file", default="")
    parser.add_argument("--reference-path-presampled", action="store_true")
    parser.add_argument("--task-context-file", default="")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    if args.mode == "health":
        response = requests.get(config["service_url"].rstrip("/") + "/api/health", timeout=5)
        response.raise_for_status()
        print(json.dumps(response.json(), ensure_ascii=False, indent=2))
        return
    raw_path = None
    if args.reference_path_json:
        raw_path = json.loads(args.reference_path_json)
    elif args.reference_path_file:
        raw_path = json.loads(Path(args.reference_path_file).read_text(encoding="utf-8"))
    task_context = {}
    if args.task_context_file:
        task_context = json.loads(Path(args.task_context_file).read_text(encoding="utf-8"))
    initial_task_type = str(task_context.get("task_type") or "pointnav")
    if args.mode == "navigate" and initial_task_type != "objectnav" and not raw_path:
        raise SystemExit("--mode navigate requires --reference-path-json or --reference-path-file")
    rclpy.init()
    node = InternNavClient(config, args)
    if raw_path or initial_task_type == "objectnav":
        sampling = config["reference_path"]
        sampled = [] if initial_task_type == "objectnav" else (
            normalize_path_points(raw_path) if args.reference_path_presampled else (
            sample_reference_path(
                raw_path, sampling["sampling_mode"], sampling["fixed_count"],
                sampling["spacing_m"]
            )
            )
        )
        node.reference_path = sampled
        node.raw_path = [] if initial_task_type == "objectnav" else normalize_path_points(
            task_context.get("raw_path") or raw_path
        )
        node.map_context = None if initial_task_type == "objectnav" else task_context.get("map_context")
        node.selected_goal = None if initial_task_type == "objectnav" else (
            task_context.get("selected_goal") or sampled[-1]
        )
        node.task_type = initial_task_type
        node.goal_category = task_context.get("goal_category")
        node.service_url = str(
            task_context.get("service_url") or config["service_url"]
        ).rstrip("/")
        node.trajectory_scale = finite_trajectory_scale(
            task_context.get("trajectory_scale"),
            config.get("execution", {}).get("trajectory_scale", 1.0),
        )
        node.trajectory_tracker = valid_trajectory_tracker(
            task_context.get("trajectory_tracker"),
            config.get("execution", {}).get("trajectory_tracker", "vendor"),
        )
        node.visited_flags = [0] * len(sampled)
        node.init_session(sampled)
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        if args.mode == "navigate" and rclpy.ok():
            node.stop_navigation(wait=True)
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
