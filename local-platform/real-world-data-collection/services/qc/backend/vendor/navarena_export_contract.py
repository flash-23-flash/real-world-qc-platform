"""Pinned NavArena export helpers, mechanically copied; see navarena_provenance.json.
Copyright (c) 2026 NavArena Team; MIT license in NAVARENA_LICENSE.
"""
from __future__ import annotations
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq


def quaternion_to_rotation_matrix(quaternion: np.ndarray) -> np.ndarray:
    """
    Convert a unit quaternion to a 3x3 rotation matrix.

    Args:
        quaternion: Rotation quaternion [qx, qy, qz, qw].

    Returns:
        3x3 rotation matrix.
    """
    q = np.asarray(quaternion, dtype=np.float32)
    q = q / np.linalg.norm(q)
    x, y, z, w = q[0], q[1], q[2], q[3]

    return np.array(
        [
            [1 - 2 * (y**2 + z**2), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x**2 + z**2), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x**2 + y**2)],
        ],
        dtype=np.float32,
    )


def quaternion_to_transform_matrix(position: np.ndarray, quaternion: np.ndarray) -> np.ndarray:
    """
    Build a 4x4 rigid-body transformation matrix from position and quaternion.

    Args:
        position: Translation [x, y, z].
        quaternion: Rotation quaternion [qx, qy, qz, qw].

    Returns:
        4x4 transformation matrix.
    """
    position = np.asarray(position, dtype=np.float32)
    R = quaternion_to_rotation_matrix(quaternion)
    T = np.eye(4, dtype=np.float32)
    T[:3, :3] = R
    T[:3, 3] = position
    return T


_CHUNK_SIZE = 1000


_FPS = 10.0


_GOAL_METADATA_SCHEMA: tuple[tuple[str, pa.DataType], ...] = (
    ("goal_type", pa.string()),
    ("goal_object_category", pa.string()),
    ("goal_object_id", pa.string()),
    ("goal_position_x", pa.float64()),
    ("goal_position_y", pa.float64()),
    ("goal_position_z", pa.float64()),
    ("goals_json", pa.string()),
)


_NAV_GOAL_METADATA_SCHEMA: tuple[tuple[str, pa.DataType], ...] = (
    ("nav_goal_position_x", pa.float64()),
    ("nav_goal_position_y", pa.float64()),
    ("nav_goal_position_z", pa.float64()),
    ("nav_goal_rotation_qx", pa.float64()),
    ("nav_goal_rotation_qy", pa.float64()),
    ("nav_goal_rotation_qz", pa.float64()),
    ("nav_goal_rotation_qw", pa.float64()),
)


_DYNAMIC_AGENTS_METADATA_SCHEMA: tuple[tuple[str, pa.DataType], ...] = (
    ("dynamic_agents_json", pa.string()),
)


_REFERENCE_PATH_SCHEMA = pa.schema(
    [
        ("episode_index", pa.int64()),
        ("episode_id", pa.string()),
        ("reference_path", pa.list_(pa.list_(pa.float32(), 4))),
        ("reference_path_num_points", pa.int32()),
        ("reference_path_length_m", pa.float32()),
        ("reference_path_planner", pa.string()),
        ("reference_path_coordinate_frame", pa.string()),
        ("reference_path_source", pa.string()),
    ]
)


_GOAL_METADATA_NUMERIC_FIELDS = {
    "goal_position_x",
    "goal_position_y",
    "goal_position_z",
    *(name for name, _dtype in _NAV_GOAL_METADATA_SCHEMA),
}


@dataclass(frozen=True)
class _CameraView:
    name: str
    height_m: float
    pitch_deg: float
    extrinsic: np.ndarray
    width: int = 640
    height: int = 480
    fx: float = 320.0
    fy: float = 320.0
    cx: float = 320.0
    cy: float = 240.0
    camera_model: str = "pinhole"
    distortion_coefficients: tuple[float, ...] = ()
    output_valid_region: tuple[int, int, int, int] | None = None
    output_valid_ellipse: tuple[float, float, float, float] | None = None
    image_rotation_degrees: int = 0
    render_supersample: int = 1
    render_overscan: tuple[int, int, int, int] | None = None
    render_rgb: bool = False
    render_depth: bool = False

    def to_renderer_config(self) -> dict[str, Any]:
        config = {
            "name": self.name,
            "extrinsic": self.extrinsic.astype(float).tolist(),
            "width": self.width,
            "height": self.height,
            "fx": self.fx,
            "fy": self.fy,
            "cx": self.cx,
            "cy": self.cy,
            "camera_model": self.camera_model,
            "distortion_coefficients": list(self.distortion_coefficients),
        }
        if self.output_valid_region is not None:
            config["output_valid_region"] = list(self.output_valid_region)
        if self.output_valid_ellipse is not None:
            config["output_valid_ellipse"] = list(self.output_valid_ellipse)
        if self.image_rotation_degrees:
            config["image_rotation_degrees"] = self.image_rotation_degrees
        if self.render_supersample != 1:
            config["render_supersample"] = self.render_supersample
        if self.render_overscan is not None:
            config["render_overscan"] = list(self.render_overscan)
        return config


def _write_reference_paths_atomic(path: Path, rows: list[dict[str, Any]]) -> None:
    tmp = path.with_suffix(path.suffix + ".partial")
    table = pa.Table.from_pylist(rows, schema=_REFERENCE_PATH_SCHEMA)
    pq.write_table(table, tmp, compression="zstd")
    os.replace(tmp, path)


def _reference_path_extension() -> dict[str, Any]:
    return {
        "path": "meta/reference_paths.parquet",
        "key": "episode_index",
        "field": "reference_path",
        "format": "xyzt",
        "coordinate_frame": "world",
        "semantics": "expert_global_plan",
    }


def _base_pose_matrix(step: dict[str, Any]) -> np.ndarray:
    position = np.array(
        [
            float(step.get("position_x", 0.0)),
            float(step.get("position_y", 0.0)),
            float(step.get("position_z", 0.0)),
        ],
        dtype=np.float32,
    )
    rotation = np.array(
        [
            float(step.get("rotation_qx", 0.0)),
            float(step.get("rotation_qy", 0.0)),
            float(step.get("rotation_qz", 0.0)),
            float(step.get("rotation_qw", 1.0)),
        ],
        dtype=np.float32,
    )
    return quaternion_to_transform_matrix(position, rotation)


def _yaw_from_pose(pose: np.ndarray) -> float:
    return math.atan2(float(pose[1, 0]), float(pose[0, 0]))


def _wrap_angle(angle: float) -> float:
    return (angle + math.pi) % (2.0 * math.pi) - math.pi


def _discretize_internnav_actions(steps: list[dict[str, Any]]) -> list[int]:
    """Infer approximate InternNav discrete actions from expert controls.

    The A* MPPI expert is a continuous differential-drive controller, so a
    frame can legitimately have both linear and angular velocity.  The discrete
    field is therefore only a compatibility label.  We prioritize angular
    velocity over forward velocity so curved motion is not collapsed into
    MOVE_FORWARD everywhere.  Use ``action.continuous`` for high-fidelity
    supervision.
    """

    if not steps:
        return []

    actions: list[int] = []
    poses = [_base_pose_matrix(step) for step in steps]
    move_speed_threshold = 0.02
    turn_speed_threshold = 0.10
    translation_threshold_m = 0.002
    yaw_threshold_rad = math.radians(0.2)

    for idx, step in enumerate(steps):
        if idx == 0:
            actions.append(-1)
            continue

        linear_speed = abs(float(step.get("linear_velocity") or 0.0))
        angular_velocity = float(step.get("angular_velocity") or 0.0)

        if abs(angular_velocity) >= turn_speed_threshold:
            actions.append(2 if angular_velocity > 0.0 else 3)
            continue
        if linear_speed >= move_speed_threshold:
            actions.append(1)
            continue

        prev = poses[idx - 1]
        cur = poses[idx]
        distance = float(np.linalg.norm(cur[:2, 3] - prev[:2, 3]))
        dyaw = _wrap_angle(_yaw_from_pose(cur) - _yaw_from_pose(prev))
        if dyaw >= yaw_threshold_rad:
            actions.append(2)
        elif dyaw <= -yaw_threshold_rad:
            actions.append(3)
        elif distance > translation_threshold_m:
            actions.append(1)
        else:
            actions.append(-1)
    return actions


def _episode_schema(camera_views: list[_CameraView]) -> pa.Schema:
    fields: list[pa.Field] = [
        pa.field("action", pa.int32()),
        pa.field("action.continuous", pa.list_(pa.float32(), 2)),
        pa.field("observation.state", pa.list_(pa.float32(), 9)),
        pa.field("remaining_geodesic_dist_to_goal", pa.float32()),
        pa.field("distance_to_goal_euclidean", pa.float32()),
        pa.field("clearance_m", pa.float32()),
        pa.field("lidar", pa.list_(pa.float32(), 36)),
        pa.field("arrive", pa.bool_()),
        pa.field("collision", pa.bool_()),
        pa.field("timeout", pa.bool_()),
        pa.field("stuck", pa.bool_()),
        pa.field("done", pa.bool_()),
        pa.field("terminal_reason", pa.string()),
        pa.field("trajectory_source", pa.string()),
        pa.field("noise_level", pa.float32()),
        pa.field("bc_weight", pa.float32()),
        pa.field("critic_weight", pa.float32()),
    ]
    fields.extend(pa.field(name, dtype) for name, dtype in _GOAL_METADATA_SCHEMA)
    fields.extend(pa.field(name, dtype) for name, dtype in _NAV_GOAL_METADATA_SCHEMA)
    fields.extend(pa.field(name, dtype) for name, dtype in _DYNAMIC_AGENTS_METADATA_SCHEMA)
    pose_type = pa.list_(pa.list_(pa.float32(), 4), 4)
    goal_type = pa.list_(pa.int32(), 2)
    for view in camera_views:
        fields.extend(
            [
                pa.field(f"pose.{view.name}", pose_type),
                pa.field(f"goal.{view.name}", goal_type),
                pa.field(f"relative_goal_frame_id.{view.name}", pa.int32()),
            ]
        )
    fields.extend(
        [
            pa.field("timestamp", pa.float32()),
            pa.field("frame_index", pa.int64()),
            pa.field("episode_index", pa.int64()),
            pa.field("index", pa.int64()),
            pa.field("task_index", pa.int64()),
        ]
    )
    return pa.schema(fields)


def _fixed_float_list(value: Any, length: int) -> list[float]:
    if value is None:
        return [0.0] * length
    values = list(value)
    if not values:
        return [0.0] * length
    normalized = [float(item) for item in values[:length]]
    normalized.extend([0.0] * (length - len(normalized)))
    return normalized


def _rows_for_episode(
    *,
    steps: list[dict[str, Any]],
    episode_index: int,
    task_index: int,
    global_index_start: int,
    camera_views: list[_CameraView],
    goal_metadata: dict[str, Any] | None = None,
    nav_goal_metadata: dict[str, Any] | None = None,
    dynamic_agents_metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    actions = _discretize_internnav_actions(steps)
    goal_metadata = goal_metadata or {}
    nav_goal_metadata = nav_goal_metadata or {}
    dynamic_agents_metadata = dynamic_agents_metadata or {}
    for frame_idx, step in enumerate(steps):
        base_pose = _base_pose_matrix(step)
        linear_velocity = float(step.get("linear_velocity") or 0.0)
        angular_velocity = float(step.get("angular_velocity") or 0.0)
        row: dict[str, Any] = {
            "action": actions[frame_idx],
            "action.continuous": [linear_velocity, angular_velocity],
            "observation.state": [
                float(step.get("position_x", 0.0)),
                float(step.get("position_y", 0.0)),
                float(step.get("position_z", 0.0)),
                float(step.get("rotation_qx", 0.0)),
                float(step.get("rotation_qy", 0.0)),
                float(step.get("rotation_qz", 0.0)),
                float(step.get("rotation_qw", 1.0)),
                linear_velocity,
                angular_velocity,
            ],
            "timestamp": float(step.get("timestamp", 0.0)),
            "frame_index": frame_idx,
            "episode_index": episode_index,
            "index": global_index_start + frame_idx,
            "task_index": task_index,
            "remaining_geodesic_dist_to_goal": step.get(
                "remaining_geodesic_dist_to_goal"),
            "distance_to_goal_euclidean": step.get(
                "distance_to_goal_euclidean"),
            "clearance_m": step.get("clearance_m"),
            "lidar": _fixed_float_list(step.get("lidar"), 36),
            "arrive": step.get("arrive"),
            "collision": step.get("collision"),
            "timeout": step.get("timeout"),
            "stuck": step.get("stuck"),
            "done": step.get("done"),
            "terminal_reason": step.get("terminal_reason"),
            "trajectory_source": step.get("trajectory_source"),
            "noise_level": step.get("noise_level"),
            "bc_weight": step.get("bc_weight"),
            "critic_weight": step.get("critic_weight"),
        }
        row.update(goal_metadata)
        row.update(nav_goal_metadata)
        row.update(dynamic_agents_metadata)
        for view in camera_views:
            pose = base_pose @ view.extrinsic
            row[f"pose.{view.name}"] = pose.astype(np.float32).tolist()
            row[f"goal.{view.name}"] = [-1, -1]
            row[f"relative_goal_frame_id.{view.name}"] = -1
        rows.append(row)
    return rows


def _numeric_stats(values: np.ndarray) -> dict[str, Any]:
    if values.ndim == 1:
        values = values.reshape(-1, 1)
    return {
        "min": values.min(axis=0).tolist(),
        "max": values.max(axis=0).tolist(),
        "mean": values.mean(axis=0).tolist(),
        "std": values.std(axis=0).tolist(),
        "count": [int(values.shape[0])],
    }


def _episode_stats(episode_index: int, rows: list[dict[str, Any]], camera_views: list[_CameraView]) -> dict[str, Any]:
    stats: dict[str, Any] = {}
    if not rows:
        return {"episode_index": episode_index, "stats": stats}

    scalar_keys = ["action", "timestamp", "frame_index", "episode_index", "index", "task_index"]
    for key in scalar_keys:
        stats[key] = _numeric_stats(np.asarray([row[key] for row in rows], dtype=np.float64))
    for key in sorted(_GOAL_METADATA_NUMERIC_FIELDS):
        values = [row.get(key) for row in rows]
        if all(value is not None for value in values):
            stats[key] = _numeric_stats(np.asarray(values, dtype=np.float64))
    stats["action.continuous"] = _numeric_stats(
        np.asarray([row["action.continuous"] for row in rows], dtype=np.float64)
    )
    stats["observation.state"] = _numeric_stats(
        np.asarray([row["observation.state"] for row in rows], dtype=np.float64)
    )

    for view in camera_views:
        pose_key = f"pose.{view.name}"
        goal_key = f"goal.{view.name}"
        rel_key = f"relative_goal_frame_id.{view.name}"
        stats[pose_key] = _numeric_stats(np.asarray([row[pose_key] for row in rows], dtype=np.float64))
        stats[goal_key] = _numeric_stats(np.asarray([row[goal_key] for row in rows], dtype=np.float64))
        stats[rel_key] = _numeric_stats(np.asarray([row[rel_key] for row in rows], dtype=np.float64))
    return {"episode_index": episode_index, "stats": stats}


def _build_info(
    *,
    total_episodes: int,
    total_frames: int,
    total_chunks: int,
    total_images: int,
    fps: float,
    splits: dict[str, str],
    camera_views: list[_CameraView],
    rgb_image_views: list[_CameraView],
    depth_image_views: list[_CameraView],
) -> dict[str, Any]:
    features: dict[str, Any] = {
        "action": {"dtype": "int32", "shape": [1], "names": ["action_index"]},
        "action.continuous": {
            "dtype": "float32",
            "shape": [2],
            "names": ["linear_velocity", "angular_velocity"],
        },
        "observation.state": {
            "dtype": "float32",
            "shape": [9],
            "names": [
                "position_x",
                "position_y",
                "position_z",
                "rotation_qx",
                "rotation_qy",
                "rotation_qz",
                "rotation_qw",
                "linear_velocity",
                "angular_velocity",
            ],
        },
    }
    for name, dtype in (
        *_GOAL_METADATA_SCHEMA,
        *_NAV_GOAL_METADATA_SCHEMA,
        *_DYNAMIC_AGENTS_METADATA_SCHEMA,
    ):
        if pa.types.is_string(dtype):
            feature_dtype = "string"
        elif pa.types.is_float64(dtype):
            feature_dtype = "float64"
        else:
            feature_dtype = str(dtype)
        features[name] = {
            "dtype": feature_dtype,
            "shape": [1],
            "names": [name],
        }
    for view in camera_views:
        features[f"pose.{view.name}"] = {
            "dtype": "float32",
            "shape": [4, 4],
            "names": [f"pose.{view.name}"],
        }
        features[f"goal.{view.name}"] = {
            "dtype": "int32",
            "shape": [2],
            "names": [f"goal.{view.name}"],
        }
        features[f"relative_goal_frame_id.{view.name}"] = {
            "dtype": "int32",
            "shape": [1],
            "names": [f"relative_goal_frame_id.{view.name}"],
        }
    for view in rgb_image_views:
        features[f"observation.images.rgb.{view.name}"] = {
            "dtype": "image",
            "shape": [view.height, view.width, 3],
            "names": ["height", "width", "channel"],
        }
    for view in depth_image_views:
        features[f"observation.images.depth.{view.name}"] = {
            "dtype": "image",
            "shape": [view.height, view.width, 1],
            "names": ["height", "width", "depth_mm"],
        }
    features.update(
        {
            "timestamp": {"dtype": "float32", "shape": [1], "names": None},
            "frame_index": {"dtype": "int64", "shape": [1], "names": None},
            "episode_index": {"dtype": "int64", "shape": [1], "names": None},
            "index": {"dtype": "int64", "shape": [1], "names": None},
            "task_index": {"dtype": "int64", "shape": [1], "names": None},
        }
    )
    return {
        "codebase_version": "v2.1",
        "robot_type": "navarena_sim",
        "total_episodes": total_episodes,
        "total_frames": total_frames,
        "total_tasks": total_episodes,
        "total_videos": 0,
        "total_images": total_images,
        "total_chunks": total_chunks,
        "chunks_size": _CHUNK_SIZE,
        "fps": fps,
        "splits": splits,
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "image_path": "videos/chunk-{episode_chunk:03d}/{image_key}/episode_{episode_index:06d}_{frame_index}.{image_extension}",
        "features": features,
        "navarena_extensions": {
            "schema_version": "1.0",
            "source_format": "navarena",
            "dynamic_agents_field": "dynamic_agents_json",
            "reference_paths": _reference_path_extension(),
            "playback": {
                "rgb_path": (
                    "playback/chunk-{episode_chunk:03d}/rgb/{camera_name}/"
                    "episode_{episode_index:06d}.mp4"
                ),
                "depth_path": (
                    "playback/chunk-{episode_chunk:03d}/depth/{camera_name}/"
                    "episode_{episode_index:06d}.mp4"
                ),
            },
        },
    }


def _write_camera_metadata(meta_dir: Path, camera_views: list[_CameraView]) -> int:
    payload = {
        "schema_version": "1.0",
        "coordinate_convention": {
            "pose": "T_world_camera, camera optical frame with +z forward and +y down",
            "base_pose": "NavArena scene-world base_link pose",
            "extrinsic": "T_base_camera",
            "translation_unit": "meters",
        },
        "cameras": [
            {
                "name": view.name,
                "height_m": view.height_m,
                "pitch_deg": view.pitch_deg,
                "extrinsic": view.extrinsic.astype(float).tolist(),
                "render_rgb": view.render_rgb,
                "render_depth": view.render_depth,
                "width": view.width,
                "height": view.height,
                "fx": view.fx,
                "fy": view.fy,
                "cx": view.cx,
                "cy": view.cy,
                "camera_model": view.camera_model,
                "distortion_coefficients": list(view.distortion_coefficients),
                **(
                    {"output_valid_region": list(view.output_valid_region)}
                    if view.output_valid_region is not None
                    else {}
                ),
                "render_supersample": view.render_supersample,
                **(
                    {"render_overscan": list(view.render_overscan)}
                    if view.render_overscan is not None
                    else {}
                ),
                **(
                    {"output_valid_ellipse": list(view.output_valid_ellipse)}
                    if view.output_valid_ellipse is not None
                    else {}
                ),
                **(
                    {"image_rotation_degrees": view.image_rotation_degrees}
                    if view.image_rotation_degrees
                    else {}
                ),
            }
            for view in camera_views
        ],
    }
    with open(meta_dir / "camera_config.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    return 1
