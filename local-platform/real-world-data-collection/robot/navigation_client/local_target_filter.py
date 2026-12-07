"""Fixed-calibration local-target depth filtering for the real robot."""

from __future__ import annotations

import math
from typing import Any

import numpy as np


def quaternion_matrix(values: list[float]) -> np.ndarray:
    x, y, z, w = (float(v) for v in values)
    return np.asarray([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ], dtype=np.float64)


def map_to_base(point: list[float], pose: dict[str, Any]) -> np.ndarray:
    t_map_base = np.eye(4, dtype=np.float64)
    t_map_base[:3, :3] = quaternion_matrix(pose["rotation"])
    t_map_base[:3, 3] = np.asarray(pose["position"], dtype=np.float64)
    # Nav2 paths use z=0 as a 2-D placeholder.  Put the point on the robot's
    # current navigation plane before applying the SE(3) transform.
    p_map = np.asarray([point[0], point[1], pose["position"][2], 1.0], dtype=np.float64)
    return (np.linalg.inv(t_map_base) @ p_map)[:3]


def project_base(point_base: np.ndarray, camera: dict[str, Any]) -> tuple[list[float] | None, float]:
    t_base_camera = np.asarray(camera["t_base_camera"], dtype=np.float64)
    point_camera = np.linalg.inv(t_base_camera) @ np.r_[point_base, 1.0]
    depth = float(point_camera[2])
    if not math.isfinite(depth) or depth <= 1e-6:
        return None, depth
    u = float(camera["fx"]) * float(point_camera[0]) / depth + float(camera["cx"])
    v = float(camera["fy"]) * float(point_camera[1]) / depth + float(camera["cy"])
    if not (0 <= u < int(camera["width"]) and 0 <= v < int(camera["height"])):
        return None, depth
    return [u, v], depth


def observed_depth(depth: np.ndarray, uv: list[float], cfg: dict[str, Any]) -> tuple[float | None, int]:
    source = np.asarray(depth)
    image = source.astype(np.float32)
    if np.issubdtype(source.dtype, np.integer):
        image *= 0.001
    u, v = int(round(uv[0])), int(round(uv[1]))
    radius = max(0, int(cfg.get("depth_window_radius_px", 5)))
    y0, y1 = max(0, v - radius), min(image.shape[0], v + radius + 1)
    x0, x1 = max(0, u - radius), min(image.shape[1], u + radius + 1)
    values = image[y0:y1, x0:x1]
    valid = (
        np.isfinite(values)
        & (values >= float(cfg.get("min_depth_m", 0.3)))
        & (values <= float(cfg.get("max_depth_m", 8.0)))
    )
    count = int(valid.sum())
    if count < int(cfg.get("min_valid_pixels", 3)):
        return None, count
    return float(np.median(values[valid])), count


def classify(point: list[float], pose: dict[str, Any], depth: np.ndarray,
             cfg: dict[str, Any]) -> dict[str, Any]:
    point_base = map_to_base(point, pose)
    uv, expected = project_base(point_base, cfg["chassis_depth"])
    result: dict[str, Any] = {
        "point_map": [float(v) for v in point],
        "point_base": point_base.tolist(),
        "depth_uv": uv,
        "head_depth_uv": uv,
        "expected_depth_m": expected if math.isfinite(expected) else None,
        "observed_depth_m": None,
        "delta_m": None,
        "valid_pixels": 0,
        "state": "UNKNOWN",
    }
    if uv is None:
        return result
    measured, count = observed_depth(depth, uv, cfg)
    result["valid_pixels"] = count
    if measured is None:
        return result
    delta = expected - measured
    result.update({
        "observed_depth_m": measured,
        "delta_m": delta,
        "state": "BLOCKED" if delta > float(cfg.get("blocked_threshold_m", 0.1)) else "CLEAR",
    })
    return result


def nearest_index(path: list[list[float]], xy: list[float]) -> int:
    distances = [(float(p[0]) - xy[0]) ** 2 + (float(p[1]) - xy[1]) ** 2 for p in path]
    return int(np.argmin(distances))


def next_reference_index(reference_path: list[list[float]], visited_flags: list[int],
                         pose: dict[str, Any], max_dist_m: float = 0.8) -> int:
    robot = np.asarray(pose["position"][:2], dtype=np.float64)
    for index, point in enumerate(reference_path):
        if index < len(visited_flags) and visited_flags[index]:
            continue
        if np.linalg.norm(robot - np.asarray(point[:2], dtype=np.float64)) < max_dist_m:
            continue
        return index
    return max(0, len(reference_path) - 1)


def filter_local_target(reference_path: list[list[float]], raw_path: list[list[float]],
                        visited_flags: list[int], pose: dict[str, Any], depth: np.ndarray,
                        cfg: dict[str, Any]) -> dict[str, Any]:
    target_index = next_reference_index(reference_path, visited_flags, pose)
    original = [float(v) for v in reference_path[target_index]]
    original_check = classify(original, pose, depth, cfg)
    raw = raw_path if raw_path else reference_path
    original_raw_index = nearest_index(raw, original[:2])
    robot_raw_index = nearest_index(raw, [float(v) for v in pose["position"][:2]])
    selected = original
    selected_check = original_check
    selected_raw_index = original_raw_index
    checks = 1
    if original_check["state"] == "BLOCKED" and original_raw_index >= robot_raw_index and False:
        step = -1
        stop = robot_raw_index - 1 if step < 0 else robot_raw_index + 1
        for raw_index in range(original_raw_index + step, stop, step):
            candidate = [float(v) for v in raw[raw_index]]
            candidate_check = classify(candidate, pose, depth, cfg)
            checks += 1
            if candidate_check["state"] in ("CLEAR", "UNKNOWN"):
                robot_xy = np.asarray(pose["position"][:2], dtype=np.float64)
                raw_index = max(robot_raw_index, raw_index-5)
                candidate = [float(v) for v in raw[raw_index]]
                candidate_xy = np.asarray(candidate[:2], dtype=np.float64)
                if np.linalg.norm(robot_xy - candidate_xy) < float(cfg.get("max_target_distance_m", 0.5)):
                    break
                selected, selected_check, selected_raw_index = candidate, candidate_check, raw_index
                break
    projections = {}
    for label, point in (("original", original), ("filtered", selected)):
        base = map_to_base(point, pose)
        projections[label] = {
            "head_rgb_uv": project_base(base, cfg["head_rgb"])[0],
            "chassis_rgb_uv": project_base(base, cfg["chassis_rgb"])[0],
        }
    return {
        "state": original_check["state"],
        "threshold_m": float(cfg.get("blocked_threshold_m", 0.1)),
        "original_map": original,
        "filtered_map": selected,
        "sampled_target_index": target_index,
        "original_raw_index": original_raw_index,
        "filtered_raw_index": selected_raw_index,
        "robot_raw_index": robot_raw_index,
        "migrated": selected_raw_index != original_raw_index,
        "search_direction": "toward_robot",
        "checks": checks,
        "original_check": original_check,
        "filtered_check": selected_check,
        "projections": projections,
    }
