"""Coarse episode tags for NavArena expert collection.

Taxonomy version ``coarse.v1`` covers trajectory length/shape/turn/narrow plus
passthrough metadata (scene_asset, robot_type, static/dynamic obstacle counts).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np

TAXONOMY_VERSION = "coarse.v1"

# Path length buckets (meters, half-open except the last).
PATH_LENGTH_EDGES_M: tuple[float, ...] = (0.0, 5.0, 15.0, 30.0)
PATH_LENGTH_LABELS: tuple[str, ...] = ("0-5m", "5-15m", "15-30m", "30m+")

DEFAULT_ROBOT_WIDTH_M = 0.6
NARROW_SIDE_GAP_M = 0.10
NARROW_MIN_LENGTH_M = 0.5
RESAMPLE_DS_M = 0.25
SMOOTH_WINDOW_M = 1.0
MIN_PATH_FOR_SHAPE_M = 1.0
TURN_CURVATURE_RAD_PER_M = 0.35
TURN_MERGE_GAP_M = 0.5
TURN_SIGNIFICANT_DEG = 40.0
SHAPE_I_NET_TURN_DEG = 30.0
SHAPE_L_MIN_DEG = 45.0
SHAPE_L_MAX_DEG = 135.0
SHAPE_U_MIN_DEG = 135.0
SHAPE_U_MAX_DEG = 225.0
CHORD_RATIO_I_MIN = 0.85
CHORD_RATIO_U_MAX = 0.5
LIDAR_SIDE_FAN_DEG = 15.0


@dataclass(frozen=True)
class EpisodeTags:
    """Flat coarse tags plus optional metrics / provenance."""

    path_length_bucket: str = "0-5m"
    trajectory_type: str = "I"
    turn_severity: str = "straight"
    is_narrow_corridor: bool = False
    static_obstacle: int = 0
    dynamic_obstacle: int = 0
    scene_asset: str = ""
    robot_type: str = ""
    taxonomy_version: str = TAXONOMY_VERSION
    labels: tuple[str, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    borderline: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "taxonomy_version": self.taxonomy_version,
            "labels": list(self.labels),
            "coarse": {
                "path_length_bucket": self.path_length_bucket,
                "trajectory_type": self.trajectory_type,
                "turn_severity": self.turn_severity,
                "is_narrow_corridor": self.is_narrow_corridor,
                "static_obstacle": self.static_obstacle,
                "dynamic_obstacle": self.dynamic_obstacle,
                "scene_asset": self.scene_asset,
                "robot_type": self.robot_type,
            },
            "metrics": dict(self.metrics),
            "provenance": {
                **dict(self.provenance),
                "borderline": list(self.borderline),
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


def path_length_bucket(path_length_m: float) -> str:
    length = max(0.0, float(path_length_m))
    for lo, hi, label in zip(
        PATH_LENGTH_EDGES_M,
        (*PATH_LENGTH_EDGES_M[1:], float("inf")),
        PATH_LENGTH_LABELS,
        strict=True,
    ):
        if lo <= length < hi:
            return label
    return PATH_LENGTH_LABELS[-1]


def count_dynamic_obstacles(dynamic_agents: Any | None) -> int:
    """Count non-ego dynamic agents in a NavArena dynamic_agents payload."""
    if not dynamic_agents:
        return 0
    if isinstance(dynamic_agents, list):
        return sum(
            1
            for agent in dynamic_agents
            if isinstance(agent, dict) and str(agent.get("agent_id") or "") != "ego"
        )
    if isinstance(dynamic_agents, dict):
        agents = dynamic_agents.get("agents")
        if isinstance(agents, list):
            return sum(
                1
                for agent in agents
                if isinstance(agent, dict) and str(agent.get("agent_id") or "") != "ego"
            )
        if isinstance(agents, dict):
            return sum(1 for key in agents if str(key) != "ego")
    return 0


def count_static_obstacles(
    *,
    static_obstacle: int | None = None,
    static_objects: Sequence[Any] | None = None,
) -> int:
    if static_obstacle is not None:
        return max(0, int(static_obstacle))
    if static_objects is None:
        return 0
    return max(0, len(static_objects))


def robot_width_from_config(env_config: dict[str, Any] | None) -> float:
    cfg = env_config or {}
    if "footprint_width" in cfg:
        return float(cfg["footprint_width"])
    footprint = cfg.get("footprint")
    if isinstance(footprint, dict):
        for key in ("width", "footprint_width"):
            if key in footprint:
                return float(footprint[key])
        planning = footprint.get("planning")
        if isinstance(planning, dict) and "width" in planning:
            return float(planning["width"])
        urdf = footprint.get("urdf_collision_box")
        if isinstance(urdf, dict) and "width" in urdf:
            return float(urdf["width"])
    radius = cfg.get("robot_radius")
    if radius is not None:
        return float(radius) * 2.0
    return DEFAULT_ROBOT_WIDTH_M


def _xy_from_trajectory(trajectory: Sequence[dict[str, Any]]) -> np.ndarray:
    rows: list[list[float]] = []
    for point in trajectory:
        pos = point.get("position") or [0.0, 0.0, 0.0]
        rows.append([float(pos[0]), float(pos[1])])
    if not rows:
        return np.zeros((0, 2), dtype=np.float64)
    return np.asarray(rows, dtype=np.float64)


def _path_length(xy: np.ndarray) -> float:
    if len(xy) < 2:
        return 0.0
    return float(np.linalg.norm(np.diff(xy, axis=0), axis=1).sum())


def _resample_arclength(xy: np.ndarray, ds: float = RESAMPLE_DS_M) -> np.ndarray:
    if len(xy) == 0:
        return xy
    if len(xy) == 1:
        return xy.copy()
    seg = np.linalg.norm(np.diff(xy, axis=0), axis=1)
    s = np.concatenate([[0.0], np.cumsum(seg)])
    total = float(s[-1])
    if total < 1e-9:
        return xy[:1].copy()
    ds = max(float(ds), 1e-3)
    targets = np.arange(0.0, total, ds, dtype=np.float64)
    if targets.size == 0 or abs(targets[-1] - total) > 1e-6:
        targets = np.append(targets, total)
    xs = np.interp(targets, s, xy[:, 0])
    ys = np.interp(targets, s, xy[:, 1])
    return np.column_stack([xs, ys])


def _smooth_xy(xy: np.ndarray, window_m: float = SMOOTH_WINDOW_M, ds: float = RESAMPLE_DS_M) -> np.ndarray:
    if len(xy) < 3:
        return xy
    half = max(1, int(round(window_m / max(ds, 1e-3) / 2.0)))
    kernel = np.ones(2 * half + 1, dtype=np.float64)
    kernel /= kernel.sum()
    pad = np.pad(xy, ((half, half), (0, 0)), mode="edge")
    out = np.empty_like(xy)
    for axis in (0, 1):
        out[:, axis] = np.convolve(pad[:, axis], kernel, mode="valid")
    return out


def _headings(xy: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (s, theta, phi) for resampled XY. phi is unwrapped cumulative heading."""
    if len(xy) < 2:
        zeros = np.zeros(len(xy), dtype=np.float64)
        return zeros, zeros, zeros
    seg = np.linalg.norm(np.diff(xy, axis=0), axis=1)
    s = np.concatenate([[0.0], np.cumsum(seg)])
    dxy = np.diff(xy, axis=0)
    theta_seg = np.arctan2(dxy[:, 1], dxy[:, 0])
    theta = np.empty(len(xy), dtype=np.float64)
    theta[0] = theta_seg[0]
    theta[1:] = theta_seg
    phi = np.unwrap(theta)
    return s, theta, phi


@dataclass(frozen=True)
class _TurnEvent:
    start_s: float
    end_s: float
    delta_rad: float

    @property
    def delta_deg(self) -> float:
        return float(math.degrees(self.delta_rad))


def _turn_events(
    s: np.ndarray,
    phi: np.ndarray,
    *,
    curvature_thresh: float = TURN_CURVATURE_RAD_PER_M,
    merge_gap_m: float = TURN_MERGE_GAP_M,
    min_abs_deg: float = TURN_SIGNIFICANT_DEG,
) -> list[_TurnEvent]:
    if len(s) < 3:
        return []
    ds = np.diff(s)
    dphi = np.diff(phi)
    curv = np.zeros(len(ds), dtype=np.float64)
    mask = ds > 1e-9
    curv[mask] = dphi[mask] / ds[mask]

    raw: list[_TurnEvent] = []
    i = 0
    n = len(curv)
    while i < n:
        if abs(curv[i]) <= curvature_thresh:
            i += 1
            continue
        sign = 1.0 if curv[i] > 0 else -1.0
        j = i
        while j < n and abs(curv[j]) > curvature_thresh and (curv[j] * sign > 0):
            j += 1
        delta = float(phi[j] - phi[i]) if j > i else 0.0
        raw.append(_TurnEvent(start_s=float(s[i]), end_s=float(s[j]), delta_rad=delta))
        i = j

    if not raw:
        return []

    merged: list[_TurnEvent] = [raw[0]]
    for event in raw[1:]:
        prev = merged[-1]
        same_sign = prev.delta_rad * event.delta_rad >= 0.0
        if same_sign and (event.start_s - prev.end_s) < merge_gap_m:
            merged[-1] = _TurnEvent(
                start_s=prev.start_s,
                end_s=event.end_s,
                delta_rad=prev.delta_rad + event.delta_rad,
            )
        else:
            merged.append(event)

    min_abs = math.radians(min_abs_deg)
    return [event for event in merged if abs(event.delta_rad) >= min_abs]


def _classify_trajectory_type(
    events: Sequence[_TurnEvent],
    *,
    net_turn_deg: float,
    chord_path_ratio: float,
) -> tuple[str, list[str]]:
    borderline: list[str] = []
    significant = list(events)
    n = len(significant)

    if n == 0 and abs(net_turn_deg) < SHAPE_I_NET_TURN_DEG:
        shape = "I"
    elif n == 1:
        mag = abs(significant[0].delta_deg)
        if SHAPE_L_MIN_DEG <= mag < SHAPE_L_MAX_DEG:
            shape = "L"
        elif SHAPE_U_MIN_DEG <= mag <= SHAPE_U_MAX_DEG:
            shape = "U"
        else:
            shape = "complex"
    elif n == 2:
        a, b = significant[0].delta_rad, significant[1].delta_rad
        if a * b < 0 and abs(significant[0].delta_deg) >= SHAPE_L_MIN_DEG and abs(
            significant[1].delta_deg
        ) >= SHAPE_L_MIN_DEG:
            shape = "S"
        else:
            net = abs(math.degrees(a + b))
            if SHAPE_U_MIN_DEG <= net <= SHAPE_U_MAX_DEG and a * b >= 0:
                shape = "U"
            else:
                shape = "complex"
    elif n >= 3:
        shape = "complex"
    else:
        # Single insignificant net turn already handled; remaining same-sign nets.
        net = abs(sum(event.delta_deg for event in significant))
        if SHAPE_U_MIN_DEG <= net <= SHAPE_U_MAX_DEG:
            shape = "U"
        else:
            shape = "complex"

    if shape == "I" and chord_path_ratio < CHORD_RATIO_I_MIN:
        shape = "complex"
        borderline.append("trajectory_type")
    if shape == "U" and chord_path_ratio > CHORD_RATIO_U_MAX:
        shape = "complex"
        borderline.append("trajectory_type")
    return shape, borderline


def _turn_severity(
    events: Sequence[_TurnEvent],
    *,
    total_abs_turn_deg: float,
    min_turn_radius_m: float | None,
) -> str:
    max_event = max((abs(event.delta_deg) for event in events), default=0.0)
    radius = float("inf") if min_turn_radius_m is None else float(min_turn_radius_m)
    if total_abs_turn_deg <= 30.0:
        return "straight"
    if max_event >= 150.0 or radius < 0.5:
        return "sharp"
    if total_abs_turn_deg <= 90.0 and radius >= 1.0:
        return "gentle"
    if total_abs_turn_deg <= 270.0 or radius >= 0.5:
        return "moderate"
    return "sharp"


def _min_turn_radius_m(s: np.ndarray, phi: np.ndarray, ds: float = RESAMPLE_DS_M) -> float | None:
    if len(s) < 3:
        return None
    dphi = np.abs(np.diff(phi))
    radii = np.full(len(dphi), np.inf, dtype=np.float64)
    mask = dphi > 1e-6
    radii[mask] = ds / dphi[mask]
    finite = radii[np.isfinite(radii)]
    if finite.size == 0:
        return None
    return float(np.percentile(finite, 5))


def _yaw_from_point(point: dict[str, Any], fallback: float) -> float:
    rot = point.get("rotation")
    if not rot or len(rot) < 4:
        return fallback
    qx, qy, qz, qw = (float(rot[0]), float(rot[1]), float(rot[2]), float(rot[3]))
    # Z-up yaw from quaternion [qx, qy, qz, qw].
    siny_cosp = 2.0 * (qw * qz + qx * qy)
    cosy_cosp = 1.0 - 2.0 * (qy * qy + qz * qz)
    return float(math.atan2(siny_cosp, cosy_cosp))


def _sector_min_range(
    lidar: Sequence[float],
    yaw: float,
    offset_rad: float,
    *,
    half_fan_rad: float,
) -> float:
    if not lidar:
        return float("inf")
    n = len(lidar)
    target = yaw + offset_rad
    best = float("inf")
    for idx, distance in enumerate(lidar):
        angle = yaw + 2.0 * math.pi * float(idx) / float(n)
        delta = math.atan2(math.sin(angle - target), math.cos(angle - target))
        if abs(delta) <= half_fan_rad:
            best = min(best, float(distance))
    return best


def _narrow_metrics_from_trajectory(
    trajectory: Sequence[dict[str, Any]],
    *,
    robot_width_m: float,
) -> tuple[bool, dict[str, Any], list[str]]:
    """Detect narrow corridor using per-point lidar side gaps when available."""
    borderline: list[str] = []
    if not trajectory:
        return False, {"narrow_length_m": 0.0, "narrow_ratio": 0.0}, ["narrow"]

    half_fan = math.radians(LIDAR_SIDE_FAN_DEG)
    narrow_length = 0.0
    total_length = 0.0
    min_corridor = float("inf")
    used_lidar = False
    prev_xy: tuple[float, float] | None = None
    heading_fallback = 0.0

    for point in trajectory:
        pos = point.get("position") or [0.0, 0.0, 0.0]
        xy = (float(pos[0]), float(pos[1]))
        step = 0.0
        if prev_xy is not None:
            step = math.hypot(xy[0] - prev_xy[0], xy[1] - prev_xy[1])
            total_length += step
            if step > 1e-9:
                heading_fallback = math.atan2(xy[1] - prev_xy[1], xy[0] - prev_xy[0])
        prev_xy = xy

        lidar = point.get("lidar")
        d_left: float | None = None
        d_right: float | None = None
        if isinstance(lidar, (list, tuple)) and len(lidar) >= 8:
            used_lidar = True
            yaw = _yaw_from_point(point, heading_fallback)
            d_left = _sector_min_range(lidar, yaw, math.pi / 2.0, half_fan_rad=half_fan)
            d_right = _sector_min_range(lidar, yaw, -math.pi / 2.0, half_fan_rad=half_fan)
        elif "side_gap_left" in point and "side_gap_right" in point:
            # Already gap-to-obstacle beyond half-width.
            side_left = float(point["side_gap_left"])
            side_right = float(point["side_gap_right"])
            corridor = robot_width_m + side_left + side_right
            min_corridor = min(min_corridor, corridor)
            if max(side_left, side_right) <= NARROW_SIDE_GAP_M and step > 0.0:
                narrow_length += step
            continue

        if d_left is None or d_right is None:
            continue
        corridor = d_left + d_right
        min_corridor = min(min_corridor, corridor)
        side_left = d_left - robot_width_m * 0.5
        side_right = d_right - robot_width_m * 0.5
        if max(side_left, side_right) <= NARROW_SIDE_GAP_M and step > 0.0:
            narrow_length += step

    if not used_lidar and min_corridor == float("inf"):
        borderline.append("narrow")
        return False, {
            "narrow_length_m": 0.0,
            "narrow_ratio": 0.0,
            "min_corridor_width_m": None,
            "clearance_source": "unavailable",
        }, borderline

    is_narrow = narrow_length >= NARROW_MIN_LENGTH_M
    ratio = (narrow_length / total_length) if total_length > 1e-9 else 0.0
    # Grid/lidar quantization: mark borderline if corridor hugs the decision band.
    threshold = robot_width_m + 2.0 * NARROW_SIDE_GAP_M
    if min_corridor < float("inf") and abs(min_corridor - threshold) <= 0.05:
        borderline.append("narrow")

    return is_narrow, {
        "narrow_length_m": float(narrow_length),
        "narrow_ratio": float(ratio),
        "min_corridor_width_m": None if min_corridor == float("inf") else float(min_corridor),
        "clearance_source": "trajectory_lidar" if used_lidar else "side_gap_fields",
        "robot_width_m": float(robot_width_m),
    }, borderline


def compute_episode_tags(
    trajectory: Sequence[dict[str, Any]],
    *,
    scene_asset: str = "",
    robot_type: str = "",
    static_obstacle: int = 0,
    dynamic_obstacle: int = 0,
    robot_width_m: float = DEFAULT_ROBOT_WIDTH_M,
    path_length_m: float | None = None,
) -> EpisodeTags:
    """Compute coarse tags from an executed expert trajectory."""
    xy_raw = _xy_from_trajectory(trajectory)
    length = float(path_length_m) if path_length_m is not None else _path_length(xy_raw)
    bucket = path_length_bucket(length)

    borderline: list[str] = []
    metrics: dict[str, Any] = {
        "path_length_m": length,
        "chord_length_m": 0.0,
        "chord_path_ratio": 0.0,
        "total_abs_turn_deg": 0.0,
        "turn_density_deg_per_m": 0.0,
        "max_event_turn_deg": 0.0,
        "min_turn_radius_m": None,
        "turn_event_count": 0,
        "turn_events": [],
    }

    if length < MIN_PATH_FOR_SHAPE_M or len(xy_raw) < 2:
        trajectory_type = "degenerate"
        turn_severity = "straight"
        borderline.append("trajectory_type")
    else:
        xy = _smooth_xy(_resample_arclength(xy_raw))
        s, _theta, phi = _headings(xy)
        chord = float(np.linalg.norm(xy[-1] - xy[0]))
        ratio = chord / length if length > 1e-9 else 0.0
        events = _turn_events(s, phi)
        net_turn_deg = float(math.degrees(phi[-1] - phi[0])) if len(phi) else 0.0
        trajectory_type, shape_border = _classify_trajectory_type(
            events,
            net_turn_deg=net_turn_deg,
            chord_path_ratio=ratio,
        )
        borderline.extend(shape_border)
        total_abs = float(sum(abs(event.delta_deg) for event in events))
        min_radius = _min_turn_radius_m(s, phi)
        turn_severity = _turn_severity(
            events,
            total_abs_turn_deg=total_abs if events else abs(net_turn_deg),
            min_turn_radius_m=min_radius,
        )
        metrics.update(
            {
                "chord_length_m": chord,
                "chord_path_ratio": ratio,
                "total_abs_turn_deg": total_abs if events else abs(net_turn_deg),
                "turn_density_deg_per_m": (total_abs / length) if length > 1e-9 else 0.0,
                "max_event_turn_deg": max((abs(e.delta_deg) for e in events), default=0.0),
                "min_turn_radius_m": min_radius,
                "turn_event_count": len(events),
                "turn_events": [
                    {
                        "start_s": event.start_s,
                        "end_s": event.end_s,
                        "delta_deg": event.delta_deg,
                    }
                    for event in events
                ],
            }
        )

    is_narrow, narrow_metrics, narrow_border = _narrow_metrics_from_trajectory(
        trajectory,
        robot_width_m=robot_width_m,
    )
    borderline.extend(narrow_border)
    metrics.update(narrow_metrics)

    labels = (
        f"len:{bucket}",
        f"shape:{trajectory_type}",
        f"turn:{turn_severity}",
        f"narrow:{'yes' if is_narrow else 'no'}",
    )
    if scene_asset:
        labels = (*labels, f"scene:{scene_asset}")
    if robot_type:
        labels = (*labels, f"robot:{robot_type}")

    provenance = {
        "source": "expert_episode_builder",
        "taxonomy_version": TAXONOMY_VERSION,
        "path_length_source": "trajectory_xy" if path_length_m is None else "provided",
        "clearance_source": narrow_metrics.get("clearance_source", "unavailable"),
        "robot_width_m": float(robot_width_m),
    }

    return EpisodeTags(
        path_length_bucket=bucket,
        trajectory_type=trajectory_type,
        turn_severity=turn_severity,
        is_narrow_corridor=is_narrow,
        static_obstacle=max(0, int(static_obstacle)),
        dynamic_obstacle=max(0, int(dynamic_obstacle)),
        scene_asset=str(scene_asset or ""),
        robot_type=str(robot_type or ""),
        taxonomy_version=TAXONOMY_VERSION,
        labels=labels,
        metrics=metrics,
        provenance=provenance,
        borderline=tuple(dict.fromkeys(borderline)),
    )


def tags_from_config_and_trajectory(
    trajectory: Sequence[dict[str, Any]],
    *,
    task_config: dict[str, Any] | None = None,
    env_config: dict[str, Any] | None = None,
    dynamic_agents: Any | None = None,
    scene_asset: str | None = None,
    robot_type: str | None = None,
    static_obstacle: int | None = None,
) -> EpisodeTags:
    """Resolve passthrough fields from config, then compute geometry tags."""
    task = task_config or {}
    env = env_config or {}

    resolved_scene = scene_asset
    if resolved_scene is None:
        resolved_scene = str(task.get("scene_asset") or env.get("scene_asset") or "")

    resolved_robot = robot_type
    if resolved_robot is None:
        resolved_robot = str(task.get("robot_type") or env.get("robot_type") or "")

    static_objects = task.get("static_objects") or task.get("manaenv_static_objects")
    if not isinstance(static_objects, list):
        static_objects = None
    resolved_static = count_static_obstacles(
        static_obstacle=static_obstacle
        if static_obstacle is not None
        else (int(task["static_obstacle"]) if "static_obstacle" in task else None),
        static_objects=static_objects,
    )

    return compute_episode_tags(
        trajectory,
        scene_asset=resolved_scene,
        robot_type=resolved_robot,
        static_obstacle=resolved_static,
        dynamic_obstacle=count_dynamic_obstacles(dynamic_agents),
        robot_width_m=robot_width_from_config(env),
    )
