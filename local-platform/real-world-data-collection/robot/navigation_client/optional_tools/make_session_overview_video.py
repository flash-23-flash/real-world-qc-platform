#!/usr/bin/env python3
"""Compose a real-world inference session into a side-by-side debug video."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

import cv2
import numpy as np


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def yaw_from_quat_xyzw(quat: list[float]) -> float:
    x, y, z, w = [float(v) for v in quat[:4]]
    return math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))


def world_to_px(point: list[float], map_context: dict[str, Any]) -> tuple[int, int]:
    resolution = float(map_context["resolution"])
    origin = map_context.get("origin", [0.0, 0.0, 0.0])
    width = int(map_context["width"])
    height = int(map_context["height"])
    yaw = float(origin[2]) if len(origin) >= 3 else 0.0
    dx = float(point[0]) - float(origin[0])
    dy = float(point[1]) - float(origin[1])
    mx = math.cos(-yaw) * dx - math.sin(-yaw) * dy
    my = math.sin(-yaw) * dx + math.cos(-yaw) * dy
    px = int(round(mx / resolution))
    py = int(round((height - 1) - my / resolution))
    return max(-width, min(2 * width, px)), max(-height, min(2 * height, py))


def draw_polyline(
    image: np.ndarray,
    points: list[list[float]],
    map_context: dict[str, Any],
    color: tuple[int, int, int],
    thickness: int,
    line_type: int = cv2.LINE_AA,
) -> None:
    if len(points) < 2:
        return
    pixels = np.asarray([world_to_px(point, map_context) for point in points], dtype=np.int32)
    cv2.polylines(image, [pixels], False, color, thickness, line_type)


def trajectory_to_world(meta: dict[str, Any]) -> list[list[float]]:
    pose = meta.get("pose") or {}
    position = pose.get("position") or [0.0, 0.0, 0.0]
    rotation = pose.get("rotation") or [0.0, 0.0, 0.0, 1.0]
    yaw = yaw_from_quat_xyzw(rotation)
    trajectory = meta.get("trajectory") or []
    world: list[list[float]] = []
    for point in trajectory:
        if len(point) < 2:
            continue
        forward, left = float(point[0]), float(point[1])
        x = float(position[0]) + math.cos(yaw) * forward - math.sin(yaw) * left
        y = float(position[1]) + math.sin(yaw) * forward + math.cos(yaw) * left
        world.append([x, y, 0.0])
    return world


def resize_pad(image: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    target_w, target_h = size
    h, w = image.shape[:2]
    if h == 0 or w == 0:
        return np.zeros((target_h, target_w, 3), dtype=np.uint8)
    scale = min(target_w / w, target_h / h)
    new_w, new_h = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    resized = cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA)
    canvas = np.zeros((target_h, target_w, 3), dtype=np.uint8)
    x0 = (target_w - new_w) // 2
    y0 = (target_h - new_h) // 2
    canvas[y0:y0 + new_h, x0:x0 + new_w] = resized
    return canvas


def crop_map(
    full_map: np.ndarray,
    center_px: tuple[int, int],
    output_size: tuple[int, int],
    crop_m: float,
    map_context: dict[str, Any],
) -> np.ndarray:
    out_w, out_h = output_size
    resolution = float(map_context["resolution"])
    crop_w = max(out_w, int(round(crop_m / resolution)))
    crop_h = max(out_h, int(round(crop_w * out_h / out_w)))
    cx, cy = center_px
    x0 = max(0, min(full_map.shape[1] - crop_w, cx - crop_w // 2))
    y0 = max(0, min(full_map.shape[0] - crop_h, cy - crop_h // 2))
    x1 = min(full_map.shape[1], x0 + crop_w)
    y1 = min(full_map.shape[0], y0 + crop_h)
    crop = full_map[y0:y1, x0:x1]
    return cv2.resize(crop, output_size, interpolation=cv2.INTER_AREA)


def put_label(image: np.ndarray, text: str, origin: tuple[int, int]) -> None:
    cv2.putText(image, text, origin, cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 0), 3, cv2.LINE_AA)
    cv2.putText(image, text, origin, cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)


def render_map_panel(
    base_map: np.ndarray,
    map_context: dict[str, Any],
    session: dict[str, Any],
    metas: list[dict[str, Any]],
    index: int,
    size: tuple[int, int],
    crop_m: float,
) -> np.ndarray:
    canvas = base_map.copy()
    raw_path = session.get("raw_path") or []
    reference_path = session.get("reference_path") or []
    selected_goal = session.get("selected_goal") or (reference_path[-1] if reference_path else None)
    draw_polyline(canvas, raw_path, map_context, (255, 120, 0), 2)
    draw_polyline(canvas, reference_path, map_context, (255, 0, 255), 4)
    walked = [m["pose"]["position"] for m in metas[: index + 1] if (m.get("pose") or {}).get("position")]
    draw_polyline(canvas, walked, map_context, (0, 220, 0), 4)
    future = trajectory_to_world(metas[index])
    draw_polyline(canvas, future, map_context, (0, 220, 255), 3)
    if selected_goal:
        gx, gy = world_to_px(selected_goal, map_context)
        cv2.circle(canvas, (gx, gy), 10, (255, 255, 0), -1, cv2.LINE_AA)
    pose = metas[index].get("pose") or {}
    position = pose.get("position") or [0.0, 0.0, 0.0]
    rotation = pose.get("rotation") or [0.0, 0.0, 0.0, 1.0]
    robot_px = world_to_px(position, map_context)
    cv2.circle(canvas, robot_px, 9, (0, 0, 255), -1, cv2.LINE_AA)
    yaw = yaw_from_quat_xyzw(rotation)
    heading_world = [
        float(position[0]) + math.cos(yaw) * 0.8,
        float(position[1]) + math.sin(yaw) * 0.8,
        0.0,
    ]
    cv2.arrowedLine(canvas, robot_px, world_to_px(heading_world, map_context), (0, 0, 255), 3, cv2.LINE_AA)
    panel = crop_map(canvas, robot_px, size, crop_m, map_context)
    put_label(panel, "Map: blue raw | magenta ref | green walked | yellow future", (12, 24))
    return panel


def frame_indices(session_dir: Path) -> list[int]:
    indices: list[int] = []
    for meta_path in sorted((session_dir / "metadata").glob("*.json")):
        stem = meta_path.stem
        if stem.isdigit() and (session_dir / f"{stem}.jpg").exists():
            indices.append(int(stem))
    return indices


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("session_dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--fps", type=float, default=2.0)
    parser.add_argument("--map-crop-m", type=float, default=18.0)
    args = parser.parse_args()

    session_dir = args.session_dir
    session = load_json(session_dir / "session_context.json")
    map_context = session["map_context"]
    raw_map = cv2.imread(str(session_dir / "map.png"), cv2.IMREAD_COLOR)
    if raw_map is None:
        raise FileNotFoundError(session_dir / "map.png")
    indices = frame_indices(session_dir)
    if not indices:
        raise RuntimeError(f"no frames found in {session_dir}")
    metas = [load_json(session_dir / "metadata" / f"{idx:04d}.json") for idx in indices]
    output = args.output or session_dir / "session_overview.mp4"
    frame_size = (1280, 960)
    writer = cv2.VideoWriter(
        str(output), cv2.VideoWriter_fourcc(*"mp4v"), args.fps, frame_size
    )
    if not writer.isOpened():
        raise RuntimeError(f"failed to open video writer: {output}")
    for out_index, idx in enumerate(indices):
        front = cv2.imread(str(session_dir / f"{idx:04d}.jpg"), cv2.IMREAD_COLOR)
        bev = cv2.imread(str(session_dir / f"{idx:04d}_bev.jpg"), cv2.IMREAD_COLOR)
        if front is None:
            continue
        left = resize_pad(front, (640, 960))
        if bev is None:
            bev = np.zeros((480, 640, 3), dtype=np.uint8)
            put_label(bev, f"{idx:04d}_bev.jpg missing", (12, 28))
        else:
            bev = resize_pad(bev, (640, 480))
        map_panel = render_map_panel(
            raw_map, map_context, session, metas, out_index, (640, 480), args.map_crop_m
        )
        put_label(left, f"Step {idx:04d}", (12, 28))
        put_label(bev, "BEV debug", (12, 28))
        right = np.vstack([map_panel, bev])
        writer.write(np.hstack([left, right]))
    writer.release()
    print(output)


if __name__ == "__main__":
    main()
