#!/usr/bin/env python3
"""Compute-only A* planner over a saved ROS occupancy-grid map.

This planner deliberately ignores the live perception costmap.  It is used only
to produce a reference path for the VLN model; it never publishes a ROS goal,
trajectory, or velocity command.
"""

from __future__ import annotations

import argparse
import heapq
import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np
import yaml
from PIL import Image

from reference_path import sample_reference_path

RESULT_PREFIX = "STATIC_PLAN_RESULT_JSON="


class StaticGridPlanner:
    def __init__(
        self,
        yaml_path: str | Path,
        *,
        inflation_radius_m: float = 0.0,
        allow_unknown: bool = False,
    ) -> None:
        self.yaml_path = Path(yaml_path)
        metadata = yaml.safe_load(self.yaml_path.read_text(encoding="utf-8"))
        image_path = Path(metadata["image"])
        if not image_path.is_absolute():
            image_path = self.yaml_path.parent / image_path
        image = np.asarray(Image.open(image_path).convert("L"), dtype=np.uint8)
        if bool(int(metadata.get("negate", 0))):
            occupancy = image.astype(np.float32) / 255.0
        else:
            occupancy = (255.0 - image.astype(np.float32)) / 255.0
        occupied = occupancy > float(metadata.get("occupied_thresh", 0.65))
        unknown = occupancy >= float(metadata.get("free_thresh", 0.196))
        blocked_image = occupied | (unknown if not allow_unknown else False)

        # PGM rows run top-to-bottom; ROS map cell y runs bottom-to-top.
        self.blocked = np.flipud(blocked_image).copy()
        self.height, self.width = self.blocked.shape
        self.resolution = float(metadata["resolution"])
        origin = metadata.get("origin", [0.0, 0.0, 0.0])
        self.origin_x, self.origin_y, self.origin_yaw = map(float, origin[:3])
        self.inflation_radius_m = max(0.0, float(inflation_radius_m))
        self.inflation_cells = int(math.ceil(self.inflation_radius_m / self.resolution))
        self.traversable = self._make_traversable(self.inflation_cells)

    def _make_traversable(self, radius: int) -> np.ndarray:
        if radius <= 0:
            return ~self.blocked
        # Integral-image square dilation is dependency-free and conservative.
        integral = np.pad(self.blocked.astype(np.uint32), ((1, 0), (1, 0)))
        integral = integral.cumsum(axis=0).cumsum(axis=1)
        ys = np.arange(self.height)
        xs = np.arange(self.width)
        y0, y1 = np.maximum(ys - radius, 0), np.minimum(ys + radius + 1, self.height)
        x0, x1 = np.maximum(xs - radius, 0), np.minimum(xs + radius + 1, self.width)
        counts = (
            integral[y1[:, None], x1[None, :]]
            - integral[y0[:, None], x1[None, :]]
            - integral[y1[:, None], x0[None, :]]
            + integral[y0[:, None], x0[None, :]]
        )
        return counts == 0

    def world_to_cell(self, point: list[float]) -> tuple[int, int]:
        dx, dy = float(point[0]) - self.origin_x, float(point[1]) - self.origin_y
        c, s = math.cos(self.origin_yaw), math.sin(self.origin_yaw)
        mx = (c * dx + s * dy) / self.resolution
        my = (-s * dx + c * dy) / self.resolution
        return math.floor(mx), math.floor(my)

    def cell_to_world(self, cell: tuple[int, int]) -> list[float]:
        mx = (cell[0] + 0.5) * self.resolution
        my = (cell[1] + 0.5) * self.resolution
        c, s = math.cos(self.origin_yaw), math.sin(self.origin_yaw)
        return [
            self.origin_x + c * mx - s * my,
            self.origin_y + s * mx + c * my,
            0.0,
        ]

    def _in_bounds(self, cell: tuple[int, int]) -> bool:
        return 0 <= cell[0] < self.width and 0 <= cell[1] < self.height

    def snap(self, cell: tuple[int, int], radius_m: float) -> tuple[tuple[int, int], float]:
        if self._in_bounds(cell) and self.traversable[cell[1], cell[0]]:
            return cell, 0.0
        radius = max(0, int(math.ceil(float(radius_m) / self.resolution)))
        x0, y0 = cell
        min_x, max_x = max(0, x0 - radius), min(self.width - 1, x0 + radius)
        min_y, max_y = max(0, y0 - radius), min(self.height - 1, y0 + radius)
        if min_x > max_x or min_y > max_y:
            raise ValueError("point lies outside the map and snap radius")
        window = self.traversable[min_y:max_y + 1, min_x:max_x + 1]
        candidates = np.argwhere(window)
        if not len(candidates):
            raise ValueError(f"no free grid cell within {radius_m:.2f}m")
        candidate_x = candidates[:, 1] + min_x
        candidate_y = candidates[:, 0] + min_y
        distances_sq = (candidate_x - x0) ** 2 + (candidate_y - y0) ** 2
        index = int(np.argmin(distances_sq))
        distance = math.sqrt(float(distances_sq[index])) * self.resolution
        if distance > float(radius_m) + 1e-9:
            raise ValueError(f"no free grid cell within {radius_m:.2f}m")
        return (int(candidate_x[index]), int(candidate_y[index])), distance

    @staticmethod
    def _heuristic(x: int, y: int, gx: int, gy: int) -> float:
        dx, dy = abs(gx - x), abs(gy - y)
        return max(dx, dy) + (math.sqrt(2.0) - 1.0) * min(dx, dy)

    def astar(
        self,
        start: tuple[int, int],
        goal: tuple[int, int],
        *,
        max_expansions: int = 2_000_000,
    ) -> tuple[list[tuple[int, int]], int]:
        if start == goal:
            return [start], 0
        total = self.width * self.height
        start_id, goal_id = start[1] * self.width + start[0], goal[1] * self.width + goal[0]
        # Keep the queue and cost table at the same precision.  With float32,
        # accumulated diagonal costs on long paths differ from the Python
        # float values in the heap by more than the stale-entry tolerance;
        # valid distant nodes are then discarded and A* incorrectly reports
        # that no path exists.
        costs = np.full(total, np.inf, dtype=np.float64)
        parents = np.full(total, -1, dtype=np.int32)
        closed = np.zeros(total, dtype=np.bool_)
        costs[start_id] = 0.0
        queue: list[tuple[float, float, int]] = [
            (self._heuristic(*start, *goal), 0.0, start_id)
        ]
        diagonal = math.sqrt(2.0)
        moves = ((1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0),
                 (1, 1, diagonal), (1, -1, diagonal), (-1, 1, diagonal), (-1, -1, diagonal))
        expansions = 0
        while queue:
            _, queued_cost, current = heapq.heappop(queue)
            if closed[current] or queued_cost > float(costs[current]) + 1e-5:
                continue
            if current == goal_id:
                break
            closed[current] = True
            expansions += 1
            if expansions > max_expansions:
                raise RuntimeError(f"A* exceeded max_expansions={max_expansions}")
            x, y = current % self.width, current // self.width
            for dx, dy, step_cost in moves:
                nx, ny = x + dx, y + dy
                if not (0 <= nx < self.width and 0 <= ny < self.height):
                    continue
                if not self.traversable[ny, nx]:
                    continue
                if dx and dy and not (self.traversable[y, nx] and self.traversable[ny, x]):
                    continue
                neighbor = ny * self.width + nx
                new_cost = float(costs[current]) + step_cost
                if new_cost + 1e-5 >= float(costs[neighbor]):
                    continue
                costs[neighbor] = new_cost
                parents[neighbor] = current
                priority = new_cost + self._heuristic(nx, ny, *goal)
                heapq.heappush(queue, (priority, new_cost, neighbor))
        if parents[goal_id] < 0:
            raise RuntimeError("static-grid A* found no path between start and goal")
        cells: list[tuple[int, int]] = []
        current = goal_id
        while current >= 0:
            cells.append((current % self.width, current // self.width))
            if current == start_id:
                break
            current = int(parents[current])
        cells.reverse()
        return cells, expansions

    def plan(
        self,
        start_world: list[float],
        goal_world: list[float],
        *,
        snap_radius_m: float = 1.0,
        max_expansions: int = 2_000_000,
    ) -> dict[str, Any]:
        requested_start_cell = self.world_to_cell(start_world)
        requested_goal_cell = self.world_to_cell(goal_world)
        start_cell, start_snap_m = self.snap(requested_start_cell, snap_radius_m)
        goal_cell, goal_snap_m = self.snap(requested_goal_cell, snap_radius_m)
        cells, expansions = self.astar(start_cell, goal_cell, max_expansions=max_expansions)
        points = [self.cell_to_world(cell) for cell in cells]
        if start_snap_m == 0.0:
            points[0] = [float(start_world[0]), float(start_world[1]), 0.0]
        if goal_snap_m == 0.0:
            points[-1] = [float(goal_world[0]), float(goal_world[1]), 0.0]
        return {
            "frame_id": "map",
            "points": points,
            "count": len(points),
            "start": points[0],
            "goal": points[-1],
            "requested_start": [float(start_world[0]), float(start_world[1]), 0.0],
            "requested_goal": [float(goal_world[0]), float(goal_world[1]), 0.0],
            "start_snap_m": start_snap_m,
            "goal_snap_m": goal_snap_m,
            "inflation_radius_m": self.inflation_radius_m,
            "expanded_nodes": expansions,
            "planner_id": "StaticGridAStar",
        }


def plan_reference_path(
    *,
    yaml_path: str | Path,
    start: list[float],
    goal: list[float],
    sampling_mode: str,
    fixed_count: int,
    spacing_m: float,
    inflation_radius_m: float = 0.0,
    snap_radius_m: float = 1.0,
    allow_unknown: bool = False,
    max_expansions: int = 2_000_000,
) -> dict[str, Any]:
    total_started = time.monotonic()
    load_started = time.monotonic()
    planner = StaticGridPlanner(
        yaml_path, inflation_radius_m=inflation_radius_m, allow_unknown=allow_unknown
    )
    load_s = time.monotonic() - load_started
    search_started = time.monotonic()
    raw_path = planner.plan(
        start, goal, snap_radius_m=snap_radius_m, max_expansions=max_expansions
    )
    search_s = time.monotonic() - search_started
    sampling_started = time.monotonic()
    reference_path = sample_reference_path(
        raw_path["points"], sampling_mode, fixed_count, spacing_m
    )
    sampling_s = time.monotonic() - sampling_started
    return {
        "ok": True,
        "execution_started": False,
        "backend": "static_grid",
        "raw_path": raw_path,
        "reference_path": reference_path,
        "selected_goal": raw_path["goal"],
        "requested_goal": raw_path["requested_goal"],
        "sampling": {
            "mode": sampling_mode,
            "fixed_count": fixed_count,
            "spacing_m": spacing_m,
        },
        "timing": {
            "map_load_s": load_s,
            "astar_search_s": search_s,
            "sampling_s": sampling_s,
            "total_s": time.monotonic() - total_started,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--map-yaml", required=True)
    parser.add_argument("--start", nargs=2, required=True, type=float)
    parser.add_argument("--goal", nargs=2, required=True, type=float)
    parser.add_argument("--inflation-radius-m", type=float, default=0.0)
    parser.add_argument("--snap-radius-m", type=float, default=1.0)
    parser.add_argument("--allow-unknown", action="store_true")
    parser.add_argument("--sampling-mode", choices=("fixed_count", "spacing"), default="fixed_count")
    parser.add_argument("--fixed-count", type=int, default=5)
    parser.add_argument("--spacing-m", type=float, default=3.0)
    args = parser.parse_args()
    try:
        result = plan_reference_path(
            yaml_path=args.map_yaml,
            start=args.start,
            goal=args.goal,
            sampling_mode=args.sampling_mode,
            fixed_count=args.fixed_count,
            spacing_m=args.spacing_m,
            inflation_radius_m=args.inflation_radius_m,
            snap_radius_m=args.snap_radius_m,
            allow_unknown=args.allow_unknown,
        )
        print(RESULT_PREFIX + json.dumps(result, separators=(",", ":")), flush=True)
        return 0
    except Exception as exc:
        print(RESULT_PREFIX + json.dumps({"ok": False, "execution_started": False, "error": str(exc)}), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
