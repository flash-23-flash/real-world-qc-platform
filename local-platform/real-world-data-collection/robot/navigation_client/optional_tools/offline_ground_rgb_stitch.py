#!/usr/bin/env python3
"""Ground-plane-aware Head/Chassis RGB stitching for an offline capture."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import cv2
import numpy as np

import offline_local_target_filter as common


CANVAS_WIDTH = 1600
CANVAS_HEIGHT = 1080
HEAD_OFFSET_X = 160


def pinhole_model(model: common.CameraModel) -> common.CameraModel:
    return common.CameraModel(
        frame_id=model.frame_id,
        width=model.width,
        height=model.height,
        k=model.k.copy(),
        d=np.empty(0, dtype=np.float64),
        distortion_model="none",
    )


def undistort(image: np.ndarray, model: common.CameraModel) -> np.ndarray:
    if not model.d.size or model.distortion_model not in ("plumb_bob", "rational_polynomial"):
        return image
    return cv2.undistort(image, model.k, model.d, None, model.k)


def ground_homography(
    base_from_chassis: np.ndarray,
    chassis: common.CameraModel,
    base_from_head: np.ndarray,
    head: common.CameraModel,
) -> np.ndarray:
    chassis_points = []
    head_points = []
    for forward in np.linspace(0.35, 8.0, 28):
        for left in np.linspace(-5.0, 5.0, 41):
            point = np.asarray([forward, left, 0.0], dtype=np.float64)
            chassis_uv, _ = common.project(point, base_from_chassis, chassis)
            head_uv, _ = common.project(point, base_from_head, head)
            if chassis_uv is None or head_uv is None:
                continue
            if not (
                0 <= chassis_uv[0] < chassis.width
                and 0 <= chassis_uv[1] < chassis.height
                and -head.width <= head_uv[0] < 2 * head.width
                and -head.height <= head_uv[1] < 2 * head.height
            ):
                continue
            chassis_points.append(chassis_uv)
            head_points.append(head_uv)
    if len(chassis_points) < 4:
        raise ValueError(f"only {len(chassis_points)} shared ground points")
    matrix, _ = cv2.findHomography(
        np.asarray(chassis_points, dtype=np.float64),
        np.asarray(head_points, dtype=np.float64),
        method=0,
    )
    if matrix is None or not np.isfinite(matrix).all():
        raise ValueError("failed to estimate ground homography")
    return matrix


def ground_mask(model: common.CameraModel, base_from_camera: np.ndarray) -> np.ndarray:
    """Pixels whose pinhole ray meets the forward ground within eight metres."""
    height, width = model.height, model.width
    u, v = np.meshgrid(np.arange(width, dtype=np.float64), np.arange(height, dtype=np.float64))
    rays = np.stack(
        (
            (u - model.k[0, 2]) / model.k[0, 0],
            (v - model.k[1, 2]) / model.k[1, 1],
            np.ones_like(u),
        ),
        axis=-1,
    )
    directions = rays @ base_from_camera[:3, :3].T
    origin = base_from_camera[:3, 3]
    dz = directions[..., 2]
    scale = np.divide(-origin[2], dz, out=np.full_like(dz, np.nan), where=np.abs(dz) > 1e-8)
    x = origin[0] + scale * directions[..., 0]
    y = origin[1] + scale * directions[..., 1]
    valid = np.isfinite(scale) & (scale > 0) & (x >= 0.15) & (x <= 8.0) & (np.abs(y) <= 6.0)
    mask = (valid.astype(np.uint8) * 255)
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))


def stitch(
    head_image: np.ndarray,
    chassis_image: np.ndarray,
    head_model: common.CameraModel,
    chassis_model: common.CameraModel,
    base_from_head: np.ndarray,
    base_from_chassis: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    head_clean = undistort(head_image, head_model)
    chassis_clean = undistort(chassis_image, chassis_model)
    head_pin = pinhole_model(head_model)
    chassis_pin = pinhole_model(chassis_model)
    chassis_to_head = ground_homography(base_from_chassis, chassis_pin, base_from_head, head_pin)
    translation = np.asarray(
        [[1.0, 0.0, HEAD_OFFSET_X], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
        dtype=np.float64,
    )
    chassis_to_canvas = translation @ chassis_to_head
    warped = cv2.warpPerspective(
        chassis_clean, chassis_to_canvas, (CANVAS_WIDTH, CANVAS_HEIGHT),
        flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
    )
    source_mask = ground_mask(chassis_pin, base_from_chassis)
    warped_mask = cv2.warpPerspective(
        source_mask, chassis_to_canvas, (CANVAS_WIDTH, CANVAS_HEIGHT),
        flags=cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT,
    ) > 0
    canvas_y = np.indices(warped_mask.shape)[0]
    # The calibrated homography is valid for the floor, not for desks, walls or
    # people.  Keep the warped chassis image in the lower part of the panorama
    # so non-ground objects cannot overwrite the Head camera's distant scene.
    warped_mask &= canvas_y >= int(0.70 * head_clean.shape[0])

    canvas = np.zeros((CANVAS_HEIGHT, CANVAS_WIDTH, 3), dtype=np.float32)
    head_mask = np.zeros((CANVAS_HEIGHT, CANVAS_WIDTH), dtype=bool)
    y1 = min(head_clean.shape[0], CANVAS_HEIGHT)
    x1 = min(HEAD_OFFSET_X + head_clean.shape[1], CANVAS_WIDTH)
    head_roi = head_clean[:y1, : x1 - HEAD_OFFSET_X]
    canvas[:y1, HEAD_OFFSET_X:x1] = head_roi
    head_mask[:y1, HEAD_OFFSET_X:x1] = True

    only_chassis = warped_mask & ~head_mask
    canvas[only_chassis] = warped[only_chassis]
    overlap = warped_mask & head_mask
    if np.any(overlap):
        yy = canvas_y
        # Head dominates the distant/upper scene; Chassis gradually dominates
        # the near ground toward and below the bottom of the Head image.
        chassis_weight = np.clip((yy - 0.82 * y1) / (0.18 * y1), 0.0, 1.0)
        weight = chassis_weight[..., None]
        blended = canvas * (1.0 - weight) + warped.astype(np.float32) * weight
        canvas[overlap] = blended[overlap]
    return np.clip(canvas, 0, 255).astype(np.uint8), translation


def run(args: argparse.Namespace) -> None:
    dataset = Path(args.dataset).expanduser().resolve()
    output = Path(args.output_dir).expanduser().resolve()
    if output.exists():
        raise ValueError(f"output already exists: {output}")
    output.mkdir(parents=True)

    plan = common.load_plan(dataset)
    raw_path = np.asarray(plan["raw_path"]["points"], dtype=np.float64)
    reference = np.asarray(plan["reference_path"], dtype=np.float64)
    reference_indices = [common.nearest_path_index(raw_path, point) for point in reference]
    series, tree, _ = common.read_bag(dataset)
    base_frame = common.normalize_frame(args.base_frame)

    writer = cv2.VideoWriter(
        str(output / "head_chassis_ground_stitched.mp4"),
        cv2.VideoWriter_fourcc(*"mp4v"), args.video_fps,
        (CANVAS_WIDTH, CANVAS_HEIGHT),
    )
    if not writer.isOpened():
        raise RuntimeError("failed to create output video")

    last_stamp = -math.inf
    frames = 0
    representative_written = False
    for depth_item in series[common.HEAD_DEPTH]:
        stamp = depth_item.stamp
        if stamp - last_stamp < 1.0 / args.video_fps - 1e-6:
            continue
        pose_item = common.nearest(series[common.TRACKED_POSE], stamp)
        head_item = common.nearest(series[common.HEAD_RGB], stamp)
        chassis_item = common.nearest(series[common.CHASSIS_RGB], stamp)
        head_image = common.decode_compressed(head_item.value)
        chassis_image = common.decode_compressed(chassis_item.value)
        head_info = common.camera_model(common.nearest(series[common.HEAD_RGB_INFO], head_item.stamp).value)
        chassis_info = common.camera_model(common.nearest(series[common.CHASSIS_RGB_INFO], chassis_item.stamp).value)
        head_model = head_info.scaled_to(head_image.shape[1], head_image.shape[0])
        chassis_model = chassis_info.scaled_to(chassis_image.shape[1], chassis_image.shape[0])
        base_from_head = tree.ancestor_from_child(base_frame, head_model.frame_id, stamp)
        base_from_chassis = tree.ancestor_from_child(base_frame, chassis_model.frame_id, stamp)
        stitched, translation = stitch(
            head_image, chassis_image, head_model, chassis_model,
            base_from_head, base_from_chassis,
        )

        map_from_base = common.pose_matrix(pose_item.value)
        robot = map_from_base[:3, 3]
        robot_raw = common.nearest_path_index(raw_path, robot)
        visited = [
            raw_index <= robot_raw or np.linalg.norm(point[:2] - robot[:2]) <= args.visited_distance_m
            for raw_index, point in zip(reference_indices, reference)
        ]
        pending = [index for index, value in enumerate(visited) if not value]
        target_index = pending[0] if pending else len(reference) - 1
        target = reference[target_index].copy()
        target[2] = robot[2]
        map_from_head = map_from_base @ base_from_head
        target_uv, _ = common.project(target, map_from_head, pinhole_model(head_model))
        if target_uv is not None:
            target_canvas = (
                float(target_uv[0] + translation[0, 2]),
                float(target_uv[1] + translation[1, 2]),
            )
            common.draw_marker(stitched, target_canvas, (40, 230, 255), "LOCAL TARGET")
        cv2.putText(
            stitched, "GROUND-PLANE STITCH (non-ground objects may show parallax)",
            (22, 38), cv2.FONT_HERSHEY_SIMPLEX, 0.78, (255, 255, 255), 2, cv2.LINE_AA,
        )
        writer.write(stitched)
        if not representative_written:
            cv2.imwrite(str(output / "example_ground_stitched.jpg"), stitched)
            representative_written = True
        frames += 1
        last_stamp = stamp

    writer.release()
    summary = {
        "dataset": str(dataset),
        "method": "calibrated_ground_plane_homography_with_feather_blend",
        "canvas": [CANVAS_WIDTH, CANVAS_HEIGHT],
        "video_fps": args.video_fps,
        "frames": frames,
        "warning": "only the ground plane is geometrically aligned; non-ground objects retain parallax",
    }
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--base-frame", default="base_link")
    parser.add_argument("--video-fps", type=float, default=5.0)
    parser.add_argument("--visited-distance-m", type=float, default=0.8)
    return parser.parse_args()


if __name__ == "__main__":
    run(parse_args())
