#!/usr/bin/env python3
"""Project a fixed base_link trajectory into synchronized Head/Chassis RGB."""

from __future__ import annotations

import argparse
import bisect
import json
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

import offline_local_target_filter as common


FIXED_TIMESTAMP = 1786968583.607397079

HEAD_K = np.asarray(
    [[720.083435059, 0.0, 639.703491211],
     [0.0, 720.101379395, 353.442169189],
     [0.0, 0.0, 1.0]], dtype=np.float64,
)
HEAD_D = np.asarray(
    [-0.018271707, 0.003021500, 0.000111108, -0.000263064,
     0.0, 0.0, 0.0, 0.0], dtype=np.float64,
)
# Live base_link -> head RGB optical transform measured after setting the lift
# to 0.6 m.  Head pitch/yaw were +0.563995361/-0.000183105 rad.
T_BASE_HEAD_RGB = np.asarray(
    [[-0.000183105, -0.918013676, 0.396548682, 0.197127444],
     [-0.999999983, 0.000168093, -0.000072610, -0.000013939],
     [0.0, -0.396548688, -0.918013691, 1.436866793],
     [0.0, 0.0, 0.0, 1.0]], dtype=np.float64,
)

CHASSIS_K = np.asarray(
    [[235.211822510, 0.0, 320.601013184],
     [0.0, 235.211822510, 230.616470337],
     [0.0, 0.0, 1.0]], dtype=np.float64,
)
CHASSIS_D = np.asarray(
    [-0.010361882, -0.007487298, -0.000177136, -0.000275285,
     0.0, 0.0, 0.0, 0.0], dtype=np.float64,
)
T_BASE_CHASSIS_RGB = np.asarray(
    [[0.0, 0.342024043, 0.939691201, 0.295552589],
     [-1.0, 0.0, 0.0, -0.013500132],
     [0.0, -0.939691201, 0.342024043, 0.166208577],
     [0.0, 0.0, 0.0, 1.0]], dtype=np.float64,
)


def project_base_trajectory(
    points_base: np.ndarray,
    t_base_camera: np.ndarray,
    k: np.ndarray,
    d: np.ndarray,
) -> list[dict]:
    """Return camera coordinates and pinhole/distorted pixels for base points."""
    camera_from_base = np.linalg.inv(t_base_camera)
    rows = []
    for index, point_base in enumerate(points_base):
        point_camera_h = camera_from_base @ np.r_[point_base, 1.0]
        x, y, z = (float(value) for value in point_camera_h[:3])
        pinhole = None
        distorted = None
        if z > 1e-8:
            pinhole = [
                float(k[0, 0] * x / z + k[0, 2]),
                float(k[1, 1] * y / z + k[1, 2]),
            ]
            uv, _ = cv2.projectPoints(
                np.asarray([[[x, y, z]]], dtype=np.float64),
                np.zeros(3, dtype=np.float64),
                np.zeros(3, dtype=np.float64),
                k,
                d,
            )
            distorted = [float(value) for value in uv.reshape(2)]
        rows.append(
            {
                "index": index,
                "point_base_link": [float(value) for value in point_base],
                "point_camera": [x, y, z],
                "uv_pinhole": pinhole,
                "uv_raw_distorted": distorted,
            }
        )
    return rows


def in_image(uv: list[float] | None, image: np.ndarray) -> bool:
    return bool(
        uv is not None
        and 0 <= uv[0] < image.shape[1]
        and 0 <= uv[1] < image.shape[0]
    )


def synchronized_pair(
    head_items: list,
    chassis_items: list,
    requested_stamp: float,
    search_window_s: float,
    max_skew_s: float,
) -> tuple:
    """Select the mutually closest RGB pair near the requested timestamp."""
    chassis_stamps = [item.stamp for item in chassis_items]
    candidates = []
    for head_item in head_items:
        if abs(head_item.stamp - requested_stamp) > search_window_s:
            continue
        insert_at = bisect.bisect_left(chassis_stamps, head_item.stamp)
        for index in (insert_at - 1, insert_at):
            if not 0 <= index < len(chassis_items):
                continue
            chassis_item = chassis_items[index]
            midpoint = 0.5 * (head_item.stamp + chassis_item.stamp)
            if abs(midpoint - requested_stamp) > search_window_s:
                continue
            candidates.append(
                (
                    abs(head_item.stamp - chassis_item.stamp),
                    abs(midpoint - requested_stamp),
                    head_item,
                    chassis_item,
                )
            )
    if not candidates:
        raise ValueError(
            f"no Head/Chassis RGB pair within {search_window_s:.3f}s of "
            f"timestamp {requested_stamp:.9f}"
        )
    skew, _distance, head_item, chassis_item = min(candidates, key=lambda row: row[:2])
    if skew > max_skew_s:
        raise ValueError(
            f"best Head/Chassis RGB skew is {skew * 1000.0:.3f}ms, "
            f"exceeding --max-skew-ms={max_skew_s * 1000.0:.3f}"
        )
    return head_item, chassis_item


def draw_projection(
    image: np.ndarray, rows: list[dict], camera_name: str, timestamp: float
) -> np.ndarray:
    result = image.copy()
    distorted_points = []
    pinhole_points = []
    for row in rows:
        if in_image(row["uv_raw_distorted"], result):
            distorted_points.append(tuple(int(round(value)) for value in row["uv_raw_distorted"]))
        if in_image(row["uv_pinhole"], result):
            pinhole_points.append(tuple(int(round(value)) for value in row["uv_pinhole"]))
    if len(distorted_points) >= 2:
        cv2.polylines(result, [np.asarray(distorted_points, np.int32)], False, (40, 230, 255), 4, cv2.LINE_AA)
    if len(pinhole_points) >= 2:
        cv2.polylines(result, [np.asarray(pinhole_points, np.int32)], False, (255, 80, 220), 2, cv2.LINE_AA)
    for point in distorted_points:
        cv2.circle(result, point, 5, (40, 230, 255), -1, cv2.LINE_AA)
    for point in pinhole_points:
        cv2.drawMarker(result, point, (255, 80, 220), cv2.MARKER_CROSS, 10, 1, cv2.LINE_AA)
    if distorted_points:
        start_xyz = ",".join(f"{value:g}" for value in rows[0]["point_base_link"])
        end_xyz = ",".join(f"{value:g}" for value in rows[-1]["point_base_link"])
        cv2.putText(result, f"START ({start_xyz})", (distorted_points[0][0] + 10, distorted_points[0][1] + 22),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.62, (40, 230, 255), 2, cv2.LINE_AA)
        cv2.putText(result, f"END ({end_xyz})", (distorted_points[-1][0] + 10, distorted_points[-1][1] - 12),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.62, (40, 230, 255), 2, cv2.LINE_AA)
    cv2.putText(result, camera_name, (18, 34), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2, cv2.LINE_AA)
    cv2.putText(result, "yellow: raw+D   magenta: pinhole", (18, 66),
                cv2.FONT_HERSHEY_SIMPLEX, 0.58, (255, 255, 255), 2, cv2.LINE_AA)
    cv2.putText(result, f"stamp: {timestamp:.6f}", (18, 96),
                cv2.FONT_HERSHEY_SIMPLEX, 0.58, (255, 255, 255), 2, cv2.LINE_AA)
    return result


def compose(head: np.ndarray, chassis: np.ndarray) -> np.ndarray:
    head_panel = common.fit_image(head, 1280, 720)
    chassis_panel = common.fit_image(chassis, 960, 720)
    canvas = np.zeros((720, 2240, 3), dtype=np.uint8)
    canvas[:, :1280] = head_panel
    canvas[:, 1280:] = chassis_panel
    return canvas


def run(args: argparse.Namespace) -> None:
    dataset = Path(args.dataset).expanduser().resolve()
    output = Path(args.output_dir).expanduser().resolve()
    if output.exists():
        raise ValueError(f"output already exists: {output}")
    output.mkdir(parents=True)
    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")[:-3]

    series, _tree, _range = common.read_bag(dataset)
    head_item, chassis_item = synchronized_pair(
        series[common.HEAD_RGB],
        series[common.CHASSIS_RGB],
        args.timestamp,
        args.sync_search_window_s,
        args.max_skew_ms / 1000.0,
    )
    head_image = common.decode_compressed(head_item.value)
    chassis_image = common.decode_compressed(chassis_item.value)
    points = np.stack(
        (
            np.arange(args.start_x, args.end_x + args.step * 0.5, args.step),
            np.full(int(round((args.end_x - args.start_x) / args.step)) + 1, args.y),
            np.full(int(round((args.end_x - args.start_x) / args.step)) + 1, args.z),
        ),
        axis=1,
    )
    head_rows = project_base_trajectory(points, T_BASE_HEAD_RGB, HEAD_K, HEAD_D)
    chassis_rows = project_base_trajectory(points, T_BASE_CHASSIS_RGB, CHASSIS_K, CHASSIS_D)
    head_annotated = draw_projection(head_image, head_rows, "HEAD RGB", head_item.stamp)
    chassis_annotated = draw_projection(
        chassis_image, chassis_rows, "CHASSIS RGB", chassis_item.stamp
    )
    image_files = {
        "head_rgb": f"{run_stamp}_head_rgb_fixed_projection.jpg",
        "chassis_rgb": f"{run_stamp}_chassis_rgb_fixed_projection.jpg",
        "combined": f"{run_stamp}_head_chassis_fixed_projection.jpg",
    }
    cv2.imwrite(str(output / image_files["head_rgb"]), head_annotated)
    cv2.imwrite(str(output / image_files["chassis_rgb"]), chassis_annotated)
    cv2.imwrite(
        str(output / image_files["combined"]),
        compose(head_annotated, chassis_annotated),
    )

    report = {
        "requested_timestamp": args.timestamp,
        "run_timestamp_utc": run_stamp,
        "image_files": image_files,
        "head_rgb_timestamp": head_item.stamp,
        "chassis_rgb_timestamp": chassis_item.stamp,
        "head_chassis_skew_s": abs(head_item.stamp - chassis_item.stamp),
        "synchronization": {
            "method": "minimum pairwise header timestamp skew near requested_timestamp",
            "search_window_s": args.sync_search_window_s,
            "max_skew_ms": args.max_skew_ms,
        },
        "trajectory_base_link": {
            "start": [args.start_x, args.y, args.z],
            "end": [args.end_x, args.y, args.z],
            "step_m": args.step,
            "convention": "+x forward, +y left, +z up",
        },
        "fixed_parameters_source": {
            "intrinsics": "simulated_trashcan/EXAMPLE_MIGRATED_GEOMETRY.md",
            "head_extrinsic": "TF translation + agentic-vln joint optical rotation",
            "chassis_extrinsic": "simulated_trashcan/EXAMPLE_MIGRATED_GEOMETRY.md",
        },
        "head_rgb": head_rows,
        "chassis_rgb": chassis_rows,
        "all_head_distorted_uv_inside": all(in_image(row["uv_raw_distorted"], head_image) for row in head_rows),
        "all_chassis_distorted_uv_inside": all(in_image(row["uv_raw_distorted"], chassis_image) for row in chassis_rows),
    }
    (output / "projection_results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--timestamp", type=float, default=FIXED_TIMESTAMP)
    parser.add_argument("--sync-search-window-s", type=float, default=0.5)
    parser.add_argument("--max-skew-ms", type=float, default=20.0)
    parser.add_argument("--start-x", type=float, default=3.0)
    parser.add_argument("--end-x", type=float, default=10.0)
    parser.add_argument("--step", type=float, default=0.1)
    parser.add_argument("--y", type=float, default=1.0)
    parser.add_argument("--z", type=float, default=0.0)
    return parser.parse_args()


if __name__ == "__main__":
    run(parse_args())
