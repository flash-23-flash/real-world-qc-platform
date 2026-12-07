#!/usr/bin/env python3
"""Offline validation of sampled local-target depth filtering.

The script reads an MCAP bag directly; it never publishes ROS messages.  For
each head-depth frame it:

1. places the robot on the nearest point of the full Nav2 path;
2. chooses the first sampled reference point not yet passed/visited;
3. projects that point independently into head depth and head RGB;
4. classifies it with expected_z - median_depth > threshold;
5. when blocked, searches raw path indices backwards toward the path start,
   bounded by the robot's current raw-path index;
6. writes a JSONL report and a head/chassis composite diagnostic video.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import cv2
import numpy as np
import rosbag2_py
from rclpy.serialization import deserialize_message
from rosidl_runtime_py.utilities import get_message


HEAD_RGB = "/camera_head_front/color/image_raw/compressed"
HEAD_DEPTH = "/camera_head_front/depth/image_raw"
HEAD_RGB_INFO = "/camera_head_front/color/camera_info"
HEAD_DEPTH_INFO = "/camera_head_front/depth/camera_info"
CHASSIS_RGB = "/camera_chassis_front/color/image_raw/compressed"
CHASSIS_RGB_INFO = "/camera_chassis_front/color/camera_info"
TRACKED_POSE = "/tracked_pose"
TF_TOPIC = "/tf"
TF_STATIC_TOPIC = "/tf_static"


def stamp_seconds(stamp: Any) -> float:
    return float(stamp.sec) + float(stamp.nanosec) * 1e-9


def normalize_frame(frame: str) -> str:
    return str(frame).lstrip("/")


def quaternion_matrix(x: float, y: float, z: float, w: float) -> np.ndarray:
    norm = math.sqrt(x * x + y * y + z * z + w * w)
    if norm < 1e-12:
        return np.eye(3, dtype=np.float64)
    x, y, z, w = x / norm, y / norm, z / norm, w / norm
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def transform_matrix(translation: Any, rotation: Any) -> np.ndarray:
    result = np.eye(4, dtype=np.float64)
    result[:3, :3] = quaternion_matrix(
        float(rotation.x), float(rotation.y), float(rotation.z), float(rotation.w)
    )
    result[:3, 3] = [
        float(translation.x), float(translation.y), float(translation.z)
    ]
    return result


@dataclass
class TimedValue:
    stamp: float
    value: Any


@dataclass
class CameraModel:
    frame_id: str
    width: int
    height: int
    k: np.ndarray
    d: np.ndarray
    distortion_model: str

    def scaled_to(self, width: int, height: int) -> "CameraModel":
        """Return intrinsics expressed in the decoded image's pixel grid."""
        width = int(width)
        height = int(height)
        if width == self.width and height == self.height:
            return self
        if self.width <= 0 or self.height <= 0:
            raise ValueError(f"invalid CameraInfo size: {self.width}x{self.height}")
        scaled_k = self.k.copy()
        scaled_k[0, :] *= width / self.width
        scaled_k[1, :] *= height / self.height
        return CameraModel(
            frame_id=self.frame_id,
            width=width,
            height=height,
            k=scaled_k,
            d=self.d.copy(),
            distortion_model=self.distortion_model,
        )


@dataclass
class DepthResult:
    state: str
    reason: str
    uv: tuple[float, float] | None
    expected_depth_m: float | None
    measured_depth_m: float | None
    depth_error_m: float | None
    valid_pixels: int


class TransformTree:
    """Small timestamped TF tree sufficient for an offline bag."""

    def __init__(self) -> None:
        self.dynamic: dict[str, list[tuple[float, str, np.ndarray]]] = {}
        self.static: dict[str, tuple[str, np.ndarray]] = {}

    def add(self, message: Any, fallback_stamp: float, static: bool) -> None:
        for item in message.transforms:
            parent = normalize_frame(item.header.frame_id)
            child = normalize_frame(item.child_frame_id)
            matrix = transform_matrix(item.transform.translation, item.transform.rotation)
            item_stamp = stamp_seconds(item.header.stamp)
            stamp = item_stamp if item_stamp > 0 else fallback_stamp
            if static:
                self.static[child] = (parent, matrix)
            else:
                self.dynamic.setdefault(child, []).append((stamp, parent, matrix))

    def finalize(self) -> None:
        for values in self.dynamic.values():
            values.sort(key=lambda item: item[0])

    def edge_at(self, child: str, stamp: float) -> tuple[str, np.ndarray] | None:
        child = normalize_frame(child)
        values = self.dynamic.get(child)
        if values:
            times = [item[0] for item in values]
            index = bisect.bisect_right(times, stamp) - 1
            if index < 0:
                index = 0
            _, parent, matrix = values[index]
            return parent, matrix
        return self.static.get(child)

    def ancestor_from_child(
        self, ancestor: str, child: str, stamp: float
    ) -> np.ndarray:
        ancestor = normalize_frame(ancestor)
        current = normalize_frame(child)
        result = np.eye(4, dtype=np.float64)
        visited: set[str] = set()
        while current != ancestor:
            if current in visited:
                raise ValueError(f"TF loop while resolving {ancestor} <- {child}")
            visited.add(current)
            edge = self.edge_at(current, stamp)
            if edge is None:
                raise ValueError(f"no TF edge for {current} while resolving {ancestor} <- {child}")
            parent, parent_from_current = edge
            result = parent_from_current @ result
            current = parent
            if len(visited) > 64:
                raise ValueError(f"TF chain too long while resolving {ancestor} <- {child}")
        return result


def nearest(values: list[TimedValue], stamp: float) -> TimedValue:
    if not values:
        raise ValueError("empty timestamped series")
    times = [item.stamp for item in values]
    index = bisect.bisect_left(times, stamp)
    candidates = []
    if index < len(values):
        candidates.append(values[index])
    if index > 0:
        candidates.append(values[index - 1])
    return min(candidates, key=lambda item: abs(item.stamp - stamp))


def camera_model(message: Any) -> CameraModel:
    return CameraModel(
        frame_id=normalize_frame(message.header.frame_id),
        width=int(message.width),
        height=int(message.height),
        k=np.asarray(message.k, dtype=np.float64).reshape(3, 3),
        d=np.asarray(message.d, dtype=np.float64).reshape(-1),
        distortion_model=str(message.distortion_model).lower(),
    )


def decode_compressed(message: Any) -> np.ndarray:
    data = np.frombuffer(bytes(message.data), dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("failed to decode compressed RGB")
    return image


def decode_depth(message: Any) -> np.ndarray:
    encoding = str(message.encoding).lower()
    if encoding in ("16uc1", "mono16"):
        dtype = np.dtype(">u2" if message.is_bigendian else "<u2")
        raw = np.frombuffer(bytes(message.data), dtype=dtype)
        row_width = int(message.step) // dtype.itemsize
        return raw.reshape(int(message.height), row_width)[:, : int(message.width)].astype(
            np.float32
        ) * 0.001
    if encoding == "32fc1":
        dtype = np.dtype(">f4" if message.is_bigendian else "<f4")
        raw = np.frombuffer(bytes(message.data), dtype=dtype)
        row_width = int(message.step) // dtype.itemsize
        return raw.reshape(int(message.height), row_width)[:, : int(message.width)].astype(
            np.float32
        )
    raise ValueError(f"unsupported depth encoding: {message.encoding}")


def project(point_map: np.ndarray, map_from_camera: np.ndarray, model: CameraModel):
    camera_from_map = np.linalg.inv(map_from_camera)
    homogeneous = np.r_[point_map[:3], 1.0]
    point_camera = camera_from_map @ homogeneous
    x, y, z = point_camera[:3]
    if z <= 1e-8:
        return None, float(z)
    if model.d.size and model.distortion_model in ("plumb_bob", "rational_polynomial"):
        projected, _ = cv2.projectPoints(
            np.asarray([[[x, y, z]]], dtype=np.float64),
            np.zeros(3, dtype=np.float64),
            np.zeros(3, dtype=np.float64),
            model.k,
            model.d,
        )
        u, v = (float(value) for value in projected.reshape(2))
    else:
        u = float(model.k[0, 0] * x / z + model.k[0, 2])
        v = float(model.k[1, 1] * y / z + model.k[1, 2])
    return (u, v), float(z)


def classify_depth(
    point_map: np.ndarray,
    map_from_depth: np.ndarray,
    model: CameraModel,
    depth_m: np.ndarray,
    *,
    threshold_m: float,
    min_depth_m: float,
    max_depth_m: float,
    patch_radius_px: int,
    min_valid_pixels: int,
) -> DepthResult:
    uv, expected = project(point_map, map_from_depth, model)
    if uv is None or expected <= 0:
        return DepthResult("UNKNOWN", "behind_camera", uv, expected, None, None, 0)
    if expected < min_depth_m or expected > max_depth_m:
        return DepthResult("UNKNOWN", "outside_depth_range", uv, expected, None, None, 0)
    u, v = uv
    if u < 0 or v < 0 or u >= model.width or v >= model.height:
        return DepthResult("UNKNOWN", "outside_depth_fov", uv, expected, None, None, 0)
    cx, cy = int(round(u)), int(round(v))
    x0, x1 = max(0, cx - patch_radius_px), min(depth_m.shape[1], cx + patch_radius_px + 1)
    y0, y1 = max(0, cy - patch_radius_px), min(depth_m.shape[0], cy + patch_radius_px + 1)
    patch = depth_m[y0:y1, x0:x1]
    valid = patch[np.isfinite(patch) & (patch >= min_depth_m) & (patch <= max_depth_m)]
    if int(valid.size) < min_valid_pixels:
        return DepthResult(
            "UNKNOWN", "insufficient_valid_depth", uv, expected, None, None, int(valid.size)
        )
    measured = float(np.median(valid))
    error = float(expected - measured)
    state = "BLOCKED" if error > threshold_m else "CLEAR"
    return DepthResult(state, "depth_delta", uv, expected, measured, error, int(valid.size))


def classify_vertical_column(
    point_map: np.ndarray,
    map_from_depth: np.ndarray,
    model: CameraModel,
    depth_m: np.ndarray,
    *,
    column_height_m: float,
    column_step_m: float,
    threshold_m: float,
    min_depth_m: float,
    max_depth_m: float,
    patch_radius_px: int,
    min_valid_pixels: int,
) -> tuple[DepthResult, float | None, list[dict[str, Any]]]:
    """Check a vertical obstacle column rooted at a ground-path point.

    Carpet/floor depth is frequently invalid at grazing angles. Sampling a
    vertical column also detects low obstacles hidden from the high head camera's
    direct line of sight to the ground point.
    """
    heights = np.arange(column_step_m, column_height_m + column_step_m * 0.5, column_step_m)
    evaluations: list[tuple[float, DepthResult]] = []
    details: list[dict[str, Any]] = []
    for height in heights:
        candidate = point_map.copy()
        candidate[2] += float(height)
        result = classify_depth(
            candidate, map_from_depth, model, depth_m,
            threshold_m=threshold_m,
            min_depth_m=min_depth_m,
            max_depth_m=max_depth_m,
            patch_radius_px=patch_radius_px,
            min_valid_pixels=min_valid_pixels,
        )
        evaluations.append((float(height), result))
        details.append({"height_m": float(height), **result_dict(result)})
    blocked = [(height, result) for height, result in evaluations if result.state == "BLOCKED"]
    if blocked:
        height, result = max(
            blocked,
            key=lambda item: float(item[1].depth_error_m or -math.inf),
        )
        return result, height, details
    clear = [(height, result) for height, result in evaluations if result.state == "CLEAR"]
    if clear:
        # The largest residual is the conservative sample closest to the block
        # threshold; retain it for diagnostics.
        height, result = max(
            clear,
            key=lambda item: float(item[1].depth_error_m or -math.inf),
        )
        return result, height, details
    if evaluations:
        height, result = max(evaluations, key=lambda item: item[1].valid_pixels)
        return DepthResult(
            "UNKNOWN", "vertical_column_has_no_valid_depth", result.uv,
            result.expected_depth_m, None, None, result.valid_pixels,
        ), height, details
    return DepthResult(
        "UNKNOWN", "empty_vertical_column", None, None, None, None, 0
    ), None, details


def result_dict(result: DepthResult) -> dict[str, Any]:
    return {
        "state": result.state,
        "reason": result.reason,
        "uv": list(result.uv) if result.uv is not None else None,
        "expected_depth_m": result.expected_depth_m,
        "measured_depth_m": result.measured_depth_m,
        "depth_error_m": result.depth_error_m,
        "valid_pixels": result.valid_pixels,
    }


def pose_matrix(message: Any) -> np.ndarray:
    return transform_matrix(message.pose.position, message.pose.orientation)


def nearest_path_index(path: np.ndarray, point: np.ndarray) -> int:
    distances = np.linalg.norm(path[:, :2] - point[:2], axis=1)
    return int(np.argmin(distances))


def draw_marker(
    image: np.ndarray,
    uv: tuple[float, float] | None,
    color: tuple[int, int, int],
    label: str,
) -> None:
    if uv is None:
        return
    u, v = int(round(uv[0])), int(round(uv[1]))
    if not (0 <= u < image.shape[1] and 0 <= v < image.shape[0]):
        return
    cv2.circle(image, (u, v), 10, color, 3, cv2.LINE_AA)
    cv2.drawMarker(image, (u, v), color, cv2.MARKER_CROSS, 22, 2, cv2.LINE_AA)
    cv2.putText(
        image, label, (min(u + 12, image.shape[1] - 220), max(v - 12, 24)),
        cv2.FONT_HERSHEY_SIMPLEX, 0.65, color, 2, cv2.LINE_AA,
    )


def fit_image(image: np.ndarray, width: int, height: int) -> np.ndarray:
    scale = min(width / image.shape[1], height / image.shape[0])
    resized = cv2.resize(
        image, (max(1, int(image.shape[1] * scale)), max(1, int(image.shape[0] * scale)))
    )
    canvas = np.zeros((height, width, 3), dtype=np.uint8)
    x = (width - resized.shape[1]) // 2
    y = (height - resized.shape[0]) // 2
    canvas[y:y + resized.shape[0], x:x + resized.shape[1]] = resized
    return canvas


def depth_visualization(depth_m: np.ndarray) -> np.ndarray:
    valid = np.isfinite(depth_m) & (depth_m >= 0.25) & (depth_m <= 5.0)
    normalized = np.zeros(depth_m.shape, dtype=np.uint8)
    normalized[valid] = np.clip(
        (5.0 - depth_m[valid]) / (5.0 - 0.25) * 255.0, 0, 255
    ).astype(np.uint8)
    colored = cv2.applyColorMap(normalized, cv2.COLORMAP_TURBO)
    colored[~valid] = 0
    return colored


def inject_synthetic_obstacle(
    depth_m: np.ndarray,
    point_map: np.ndarray,
    map_from_depth: np.ndarray,
    model: CameraModel,
    *,
    column_height_m: float,
    column_step_m: float,
    depth_margin_m: float,
    radius_px: int,
    min_depth_m: float,
    max_depth_m: float,
) -> tuple[np.ndarray, int]:
    """Inject a synthetic nearer surface along the target's vertical column."""
    simulated = depth_m.copy()
    touched = np.zeros(depth_m.shape, dtype=np.uint8)
    heights = np.arange(column_step_m, column_height_m + column_step_m * 0.5, column_step_m)
    for height in heights:
        point = point_map.copy()
        point[2] += float(height)
        uv, expected = project(point, map_from_depth, model)
        if uv is None or expected <= min_depth_m + 0.05 or expected > max_depth_m:
            continue
        u, v = int(round(uv[0])), int(round(uv[1]))
        if not (0 <= u < model.width and 0 <= v < model.height):
            continue
        mask = np.zeros(depth_m.shape, dtype=np.uint8)
        cv2.circle(mask, (u, v), radius_px, 1, -1, cv2.LINE_8)
        value = max(min_depth_m, float(expected - depth_margin_m))
        select = mask.astype(bool)
        existing = simulated[select]
        valid_existing = np.isfinite(existing) & (existing >= min_depth_m)
        simulated[select] = np.where(valid_existing, np.minimum(existing, value), value)
        touched[select] = 1
    return simulated, int(touched.sum())


def compose_frame(
    head: np.ndarray,
    chassis: np.ndarray,
    depth: np.ndarray,
    lines: Iterable[str],
) -> np.ndarray:
    head_panel = fit_image(head, 960, 540)
    chassis_panel = fit_image(chassis, 720, 540)
    depth_panel = fit_image(depth, 240, 540)
    canvas = np.zeros((720, 1920, 3), dtype=np.uint8)
    canvas[:540, :960] = head_panel
    canvas[:540, 960:1680] = chassis_panel
    canvas[:540, 1680:] = depth_panel
    cv2.putText(canvas, "HEAD RGB", (20, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    cv2.putText(canvas, "CHASSIS RGB", (980, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    cv2.putText(canvas, "HEAD DEPTH", (1690, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (255, 255, 255), 2)
    for index, line in enumerate(lines):
        cv2.putText(
            canvas, line, (24, 582 + 32 * index), cv2.FONT_HERSHEY_SIMPLEX,
            0.72, (220, 235, 245), 2, cv2.LINE_AA,
        )
    return canvas


def load_plan(dataset: Path) -> dict[str, Any]:
    wrapper = json.loads((dataset / "plan_latest.json").read_text(encoding="utf-8"))
    plan = wrapper.get("plan", wrapper)
    if plan.get("fallback"):
        raise ValueError("latest plan is a single-goal fallback, not a full Nav2 path")
    if len((plan.get("raw_path") or {}).get("points") or []) < 2:
        raise ValueError("latest plan has no full raw path")
    if not plan.get("reference_path"):
        raise ValueError("latest plan has no sampled reference path")
    return plan


def read_bag(dataset: Path) -> tuple[dict[str, list[TimedValue]], TransformTree, tuple[float, float]]:
    bag_path = dataset / "rosbag"
    reader = rosbag2_py.SequentialReader()
    reader.open(
        rosbag2_py.StorageOptions(uri=str(bag_path), storage_id="mcap"),
        rosbag2_py.ConverterOptions(
            input_serialization_format="cdr", output_serialization_format="cdr"
        ),
    )
    topic_types = {item.name: item.type for item in reader.get_all_topics_and_types()}
    required = {
        HEAD_RGB, HEAD_DEPTH, HEAD_RGB_INFO, HEAD_DEPTH_INFO,
        CHASSIS_RGB, CHASSIS_RGB_INFO, TRACKED_POSE, TF_TOPIC, TF_STATIC_TOPIC,
    }
    missing = sorted(required - topic_types.keys())
    if missing:
        raise ValueError(f"bag is missing required topics: {missing}")
    message_types = {name: get_message(type_name) for name, type_name in topic_types.items() if name in required}
    series = {name: [] for name in required if name not in (TF_TOPIC, TF_STATIC_TOPIC)}
    tree = TransformTree()
    first_bag_stamp = math.inf
    last_bag_stamp = -math.inf
    while reader.has_next():
        topic, serialized, bag_stamp_ns = reader.read_next()
        if topic not in required:
            continue
        bag_stamp = float(bag_stamp_ns) * 1e-9
        first_bag_stamp = min(first_bag_stamp, bag_stamp)
        last_bag_stamp = max(last_bag_stamp, bag_stamp)
        message = deserialize_message(serialized, message_types[topic])
        if topic in (TF_TOPIC, TF_STATIC_TOPIC):
            tree.add(message, bag_stamp, topic == TF_STATIC_TOPIC)
            continue
        header_stamp = stamp_seconds(message.header.stamp)
        stamp = header_stamp if header_stamp > 0 else bag_stamp
        series[topic].append(TimedValue(stamp, message))
    for values in series.values():
        values.sort(key=lambda item: item.stamp)
    tree.finalize()
    return series, tree, (first_bag_stamp, last_bag_stamp)


def client_log_overlap(dataset: Path, bag_range: tuple[float, float]) -> dict[str, Any]:
    path = dataset / "client_navigate.jsonl"
    if not path.exists():
        return {"available": False, "used": False, "reason": "missing"}
    timestamps = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("event") == "navigate" and isinstance(row.get("timestamp"), (int, float)):
                timestamps.append(float(row["timestamp"]))
    except (OSError, ValueError) as exc:
        return {"available": True, "used": False, "reason": repr(exc)}
    if not timestamps:
        return {"available": True, "used": False, "reason": "no_navigate_rows"}
    overlap = max(min(timestamps), bag_range[0]) <= min(max(timestamps), bag_range[1])
    return {
        "available": True,
        "used": False,
        "reason": "not_implemented" if overlap else "timestamp_range_does_not_overlap",
        "log_range": [min(timestamps), max(timestamps)],
        "bag_range": list(bag_range),
    }


def run(args: argparse.Namespace) -> int:
    dataset = Path(args.dataset).expanduser().resolve()
    if not dataset.is_dir():
        raise ValueError(f"dataset does not exist: {dataset}")
    output = (
        Path(args.output_dir).expanduser().resolve()
        if args.output_dir else dataset / "offline_local_target_filter_startward"
    )
    if output.exists():
        raise ValueError(f"output already exists: {output}")
    output.mkdir(parents=True)

    plan = load_plan(dataset)
    raw_path = np.asarray(plan["raw_path"]["points"], dtype=np.float64)
    if args.reference_source == "raw_path":
        # Diagnostic mode: retain every Nav2 point so an obstacle intersecting
        # the unsampled route cannot disappear between the five reference
        # samples.  raw indices stay exact and migration remains bounded by the
        # robot's nearest raw-path index.
        reference_path = raw_path.copy()
        reference_raw_indices = list(range(len(raw_path)))
    else:
        reference_path = np.asarray(plan["reference_path"], dtype=np.float64)
        reference_raw_indices = [nearest_path_index(raw_path, point) for point in reference_path]

    series, tree, bag_range = read_bag(dataset)
    if not series[HEAD_DEPTH]:
        raise ValueError("head depth topic contains zero messages")
    if not series[HEAD_RGB] or not series[CHASSIS_RGB] or not series[TRACKED_POSE]:
        raise ValueError("RGB or tracked_pose topic contains zero messages")

    head_rgb_model = camera_model(series[HEAD_RGB_INFO][0].value)
    head_depth_model = camera_model(series[HEAD_DEPTH_INFO][0].value)
    chassis_model = camera_model(series[CHASSIS_RGB_INFO][0].value)
    base_frame = normalize_frame(args.base_frame)

    video_path = output / "head_chassis_local_target.mp4"
    writer = cv2.VideoWriter(
        str(video_path), cv2.VideoWriter_fourcc(*"mp4v"), args.video_fps, (1920, 720)
    )
    if not writer.isOpened():
        raise RuntimeError(f"failed to open video writer: {video_path}")

    report_path = output / "frame_results.jsonl"
    representative: dict[str, tuple[float, dict[str, np.ndarray]]] = {}
    state_counts = {"CLEAR": 0, "BLOCKED": 0, "UNKNOWN": 0}
    migrated_count = 0
    processed = 0
    video_frames = 0
    last_video_stamp = -math.inf

    with report_path.open("w", encoding="utf-8") as report:
        for depth_item in series[HEAD_DEPTH]:
            stamp = depth_item.stamp
            pose_item = nearest(series[TRACKED_POSE], stamp)
            head_rgb_item = nearest(series[HEAD_RGB], stamp)
            chassis_rgb_item = nearest(series[CHASSIS_RGB], stamp)
            head_image = decode_compressed(head_rgb_item.value)
            chassis_image = decode_compressed(chassis_rgb_item.value)
            depth_image = decode_depth(depth_item.value)
            # CameraInfo intrinsics are expressed in CameraInfo.width/height.
            # Compressed/raw image streams may use another resolution, so scale
            # K into the decoded pixel grid before projecting.  Select the
            # temporally nearest CameraInfo instead of assuming the first sample
            # remains valid for the complete recording.
            head_rgb_info = camera_model(nearest(series[HEAD_RGB_INFO], head_rgb_item.stamp).value)
            head_depth_info = camera_model(nearest(series[HEAD_DEPTH_INFO], stamp).value)
            chassis_info = camera_model(nearest(series[CHASSIS_RGB_INFO], chassis_rgb_item.stamp).value)
            head_rgb_info_size = [head_rgb_info.width, head_rgb_info.height]
            head_depth_info_size = [head_depth_info.width, head_depth_info.height]
            chassis_info_size = [chassis_info.width, chassis_info.height]
            head_rgb_model = head_rgb_info.scaled_to(head_image.shape[1], head_image.shape[0])
            head_depth_model = head_depth_info.scaled_to(depth_image.shape[1], depth_image.shape[0])
            chassis_model = chassis_info.scaled_to(chassis_image.shape[1], chassis_image.shape[0])
            sync_skew = {
                "pose_s": abs(pose_item.stamp - stamp),
                "head_rgb_s": abs(head_rgb_item.stamp - stamp),
                "chassis_rgb_s": abs(chassis_rgb_item.stamp - stamp),
            }
            map_from_base = pose_matrix(pose_item.value)
            robot_position = map_from_base[:3, 3]
            robot_raw_index = nearest_path_index(raw_path, robot_position)
            visited = [
                bool(raw_index <= robot_raw_index or np.linalg.norm(point[:2] - robot_position[:2]) <= args.visited_distance_m)
                for raw_index, point in zip(reference_raw_indices, reference_path)
            ]
            pending = [index for index, flag in enumerate(visited) if not flag]
            local_reference_index = pending[0] if pending else len(reference_path) - 1
            target_raw_index = reference_raw_indices[local_reference_index]
            original_target = reference_path[local_reference_index]
            # Nav2's 2-D path writes z=0 as a placeholder.  The localization
            # map used by this robot has base_link around z=-0.2 m, so treating
            # path z=0 as physical ground visibly raises projected targets.
            # Keep navigation outputs unchanged, but use the current base-link
            # z as the ground plane for camera geometry.
            original_projection_target = original_target.copy()
            original_projection_target[2] = robot_position[2] + args.ground_z_offset_m

            map_from_head_depth = map_from_base @ tree.ancestor_from_child(
                base_frame, head_depth_model.frame_id, stamp
            )
            map_from_head_rgb = map_from_base @ tree.ancestor_from_child(
                base_frame, head_rgb_model.frame_id, stamp
            )
            map_from_chassis_rgb = map_from_base @ tree.ancestor_from_child(
                base_frame, chassis_model.frame_id, stamp
            )
            synthetic_pixels = 0
            if args.simulate_obstacle:
                depth_image, synthetic_pixels = inject_synthetic_obstacle(
                    depth_image,
                    original_projection_target,
                    map_from_head_depth,
                    head_depth_model,
                    column_height_m=args.obstacle_column_height_m,
                    column_step_m=args.obstacle_column_step_m,
                    depth_margin_m=args.simulate_depth_margin_m,
                    radius_px=args.simulate_radius_px,
                    min_depth_m=args.min_depth_m,
                    max_depth_m=args.max_depth_m,
                )
            ground_result = classify_depth(
                original_projection_target, map_from_head_depth, head_depth_model, depth_image,
                threshold_m=args.obstacle_threshold_m,
                min_depth_m=args.min_depth_m,
                max_depth_m=args.max_depth_m,
                patch_radius_px=args.patch_radius_px,
                min_valid_pixels=args.min_valid_pixels,
            )
            original_result, detection_height_m, column_details = classify_vertical_column(
                original_projection_target, map_from_head_depth, head_depth_model, depth_image,
                column_height_m=args.obstacle_column_height_m,
                column_step_m=args.obstacle_column_step_m,
                threshold_m=args.obstacle_threshold_m,
                min_depth_m=args.min_depth_m,
                max_depth_m=args.max_depth_m,
                patch_radius_px=args.patch_radius_px,
                min_valid_pixels=args.min_valid_pixels,
            )
            state_counts[original_result.state] += 1

            selected_target = original_target.copy()
            selected_projection_target = original_projection_target.copy()
            selected_raw_index = target_raw_index
            selected_result = original_result
            migration_candidates = 0
            migration_status = "not_needed"
            if original_result.state == "BLOCKED":
                if robot_raw_index > target_raw_index:
                    migration_status = "invalid_interval_robot_after_target"
                else:
                    migration_status = "no_clear_candidate"
                    for raw_index in range(
                        target_raw_index - 1, robot_raw_index - 1, -1
                    ):
                        migration_candidates += 1
                        candidate = raw_path[raw_index]
                        candidate_projection = candidate.copy()
                        candidate_projection[2] = robot_position[2] + args.ground_z_offset_m
                        candidate_result, _candidate_height, _candidate_details = classify_vertical_column(
                            candidate_projection, map_from_head_depth, head_depth_model, depth_image,
                            column_height_m=args.obstacle_column_height_m,
                            column_step_m=args.obstacle_column_step_m,
                            threshold_m=args.obstacle_threshold_m,
                            min_depth_m=args.min_depth_m,
                            max_depth_m=args.max_depth_m,
                            patch_radius_px=args.patch_radius_px,
                            min_valid_pixels=args.min_valid_pixels,
                        )
                        if candidate_result.state == "CLEAR":
                            selected_target = candidate.copy()
                            selected_projection_target = candidate_projection.copy()
                            selected_raw_index = raw_index
                            selected_result = candidate_result
                            migration_status = "migrated_toward_start"
                            migrated_count += 1
                            break

            original_rgb_uv, _ = project(original_projection_target, map_from_head_rgb, head_rgb_model)
            selected_rgb_uv, _ = project(selected_projection_target, map_from_head_rgb, head_rgb_model)
            original_chassis_uv, _ = project(original_projection_target, map_from_chassis_rgb, chassis_model)
            selected_chassis_uv, _ = project(selected_projection_target, map_from_chassis_rgb, chassis_model)

            row = {
                "frame_index": processed,
                "stamp": stamp,
                "sync_skew_s": sync_skew,
                "robot_map": robot_position.tolist(),
                "robot_raw_index": robot_raw_index,
                "reference_raw_indices": reference_raw_indices,
                "visited_flags_reconstructed": [int(flag) for flag in visited],
                "local_reference_index": local_reference_index,
                "target_raw_index": target_raw_index,
                "original_target_map": original_target.tolist(),
                "projection_ground_z": float(original_projection_target[2]),
                "synthetic_obstacle": bool(args.simulate_obstacle),
                "synthetic_obstacle_pixels": synthetic_pixels,
                "ground_point_depth": result_dict(ground_result),
                "original_depth": result_dict(original_result),
                "obstacle_column_detection_height_m": detection_height_m,
                "obstacle_column_samples": column_details,
                "selected_target_map": selected_target.tolist(),
                "selected_raw_index": selected_raw_index,
                "selected_depth": result_dict(selected_result),
                "migration_status": migration_status,
                "migration_candidates_checked": migration_candidates,
                "search_interval_raw_indices": (
                    [robot_raw_index, target_raw_index]
                    if robot_raw_index <= target_raw_index else None
                ),
                "camera_geometry": {
                    "head_rgb_info_size": head_rgb_info_size,
                    "head_rgb_image_size": [head_image.shape[1], head_image.shape[0]],
                    "head_rgb_distortion_model": head_rgb_model.distortion_model,
                    "head_depth_info_size": head_depth_info_size,
                    "head_depth_image_size": [depth_image.shape[1], depth_image.shape[0]],
                    "head_depth_distortion_model": head_depth_model.distortion_model,
                    "chassis_rgb_info_size": chassis_info_size,
                    "chassis_rgb_image_size": [chassis_image.shape[1], chassis_image.shape[0]],
                    "chassis_rgb_distortion_model": chassis_model.distortion_model,
                },
                "head_rgb_uv_original": list(original_rgb_uv) if original_rgb_uv else None,
                "head_rgb_uv_selected": list(selected_rgb_uv) if selected_rgb_uv else None,
                "chassis_rgb_uv_original": list(original_chassis_uv) if original_chassis_uv else None,
                "chassis_rgb_uv_selected": list(selected_chassis_uv) if selected_chassis_uv else None,
            }
            report.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")

            if stamp - last_video_stamp >= 1.0 / args.video_fps - 1e-6:
                depth_image_color = depth_visualization(depth_image)
                state_color = {
                    "CLEAR": (60, 220, 60), "BLOCKED": (40, 40, 240), "UNKNOWN": (0, 210, 255)
                }[original_result.state]
                draw_marker(head_image, original_rgb_uv, state_color, f"ORIGINAL {original_result.state}")
                detection_point = original_projection_target.copy()
                if detection_height_m is not None:
                    detection_point[2] += detection_height_m
                detection_rgb_uv, _ = project(detection_point, map_from_head_rgb, head_rgb_model)
                detection_depth_uv, _ = project(detection_point, map_from_head_depth, head_depth_model)
                if detection_height_m is not None:
                    draw_marker(head_image, detection_rgb_uv, state_color, f"CHECK z+{detection_height_m:.1f}m")
                draw_marker(depth_image_color, detection_depth_uv, state_color, original_result.state)
                if selected_raw_index != target_raw_index:
                    draw_marker(head_image, selected_rgb_uv, (255, 220, 40), "MIGRATED")
                draw_marker(chassis_image, original_chassis_uv, state_color, "ORIGINAL")
                if selected_raw_index != target_raw_index:
                    draw_marker(chassis_image, selected_chassis_uv, (255, 220, 40), "MIGRATED")
                error_text = (
                    f"delta={original_result.depth_error_m:.3f}m"
                    if original_result.depth_error_m is not None else "delta=N/A"
                )
                composite = compose_frame(
                    head_image,
                    chassis_image,
                    depth_image_color,
                    [
                        f"column_state={original_result.state}  {error_text}  threshold={args.obstacle_threshold_m:.2f}m",
                        f"robot_raw={robot_raw_index}  target_raw={target_raw_index}  selected_raw={selected_raw_index}",
                        f"migration={migration_status}  interval={row['search_interval_raw_indices']}",
                        f"check_height={detection_height_m}m  depth_uv={original_result.uv}  valid_pixels={original_result.valid_pixels}",
                        f"synthetic={args.simulate_obstacle}  injected_pixels={synthetic_pixels}",
                    ],
                )
                writer.write(composite)
                video_frames += 1
                last_video_stamp = stamp
                key = original_result.state.lower()
                if key not in representative:
                    representative[key] = (
                        stamp,
                        {
                            "composite": composite.copy(),
                            "head_rgb": head_image.copy(),
                            "chassis_rgb": chassis_image.copy(),
                            "head_depth": depth_image_color.copy(),
                        },
                    )
                if selected_raw_index != target_raw_index and "migrated" not in representative:
                    representative["migrated"] = (
                        stamp,
                        {
                            "composite": composite.copy(),
                            "head_rgb": head_image.copy(),
                            "chassis_rgb": chassis_image.copy(),
                            "head_depth": depth_image_color.copy(),
                        },
                    )
            processed += 1

    writer.release()
    for name, (_stamp, images) in representative.items():
        cv2.imwrite(str(output / f"example_{name}.jpg"), images["composite"])
        for panel in ("head_rgb", "chassis_rgb", "head_depth"):
            cv2.imwrite(str(output / f"example_{name}_{panel}.jpg"), images[panel])

    summary = {
        "dataset": str(dataset),
        "output": str(output),
        "plan": {
            "backend": plan.get("backend"),
            "map_id": plan.get("map_id"),
            "raw_points": len(raw_path),
            "reference_points": len(reference_path),
            "reference_source": args.reference_source,
            "reference_raw_indices": reference_raw_indices,
        },
        "parameters": {
            "direction": "target_toward_start",
            "bounded_by_robot_raw_index": True,
            "visited_distance_m": args.visited_distance_m,
            "obstacle_threshold_m": args.obstacle_threshold_m,
            "depth_range_m": [args.min_depth_m, args.max_depth_m],
            "patch_radius_px": args.patch_radius_px,
            "min_valid_pixels": args.min_valid_pixels,
            "obstacle_column_height_m": args.obstacle_column_height_m,
            "obstacle_column_step_m": args.obstacle_column_step_m,
            "ground_z_mode": "tracked_pose_base_z",
            "ground_z_offset_m": args.ground_z_offset_m,
            "simulate_obstacle": args.simulate_obstacle,
            "simulate_depth_margin_m": args.simulate_depth_margin_m,
            "simulate_radius_px": args.simulate_radius_px,
            "video_fps": args.video_fps,
        },
        "camera_frames": {
            "head_rgb": head_rgb_model.frame_id,
            "head_depth": head_depth_model.frame_id,
            "chassis_rgb": chassis_model.frame_id,
        },
        "frames_processed": processed,
        "video_frames": video_frames,
        "state_counts": state_counts,
        "migrated_frames": migrated_count,
        "client_log": client_log_overlap(dataset, bag_range),
        "outputs": {
            "video": str(video_path),
            "frame_results": str(report_path),
        },
    }
    (output / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    shutil.copy2(dataset / "plan_latest.json", output / "plan_latest.json")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", help="local_target_filter_data capture directory")
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--base-frame", default="base_link")
    parser.add_argument(
        "--reference-source",
        choices=("sampled", "raw_path"),
        default="sampled",
        help="use the sampled reference path or every original Nav2 path point",
    )
    parser.add_argument("--visited-distance-m", type=float, default=0.8)
    parser.add_argument("--obstacle-threshold-m", type=float, default=0.4)
    parser.add_argument("--min-depth-m", type=float, default=0.30)
    parser.add_argument("--max-depth-m", type=float, default=8.0)
    parser.add_argument("--patch-radius-px", type=int, default=5)
    parser.add_argument("--min-valid-pixels", type=int, default=10)
    parser.add_argument("--obstacle-column-height-m", type=float, default=1.2)
    parser.add_argument("--obstacle-column-step-m", type=float, default=0.1)
    parser.add_argument("--ground-z-offset-m", type=float, default=0.0)
    parser.add_argument(
        "--simulate-obstacle", action="store_true",
        help="inject a synthetic nearer depth column at the active local target",
    )
    parser.add_argument("--simulate-depth-margin-m", type=float, default=0.8)
    parser.add_argument("--simulate-radius-px", type=int, default=18)
    parser.add_argument("--video-fps", type=float, default=5.0)
    args = parser.parse_args()
    if args.visited_distance_m <= 0 or args.obstacle_threshold_m < 0:
        parser.error("distance thresholds must be positive/non-negative")
    if args.min_depth_m <= 0 or args.max_depth_m <= args.min_depth_m:
        parser.error("invalid depth range")
    if args.patch_radius_px < 0 or args.min_valid_pixels < 1 or args.video_fps <= 0:
        parser.error("invalid patch/video parameters")
    if args.obstacle_column_height_m <= 0 or args.obstacle_column_step_m <= 0:
        parser.error("obstacle column height/step must be positive")
    if args.simulate_depth_margin_m <= args.obstacle_threshold_m:
        parser.error("simulate depth margin must exceed obstacle threshold")
    if args.simulate_radius_px < 1:
        parser.error("simulate radius must be positive")
    return args


if __name__ == "__main__":
    try:
        raise SystemExit(run(parse_args()))
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
