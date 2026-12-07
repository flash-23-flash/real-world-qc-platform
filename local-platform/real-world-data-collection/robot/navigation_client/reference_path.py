"""Reference-path validation and sampling shared by planning and execution."""

from __future__ import annotations

from typing import Any

import numpy as np


def normalize_path_points(value: Any) -> list[list[float]]:
    """Return finite ``[x, y, z]`` points without consecutive duplicates."""
    path = np.asarray(value, dtype=np.float64)
    if path.ndim != 2 or path.shape[0] < 1 or path.shape[1] not in (2, 3):
        raise ValueError("reference path must have shape [N,2] or [N,3]")
    if not np.isfinite(path).all():
        raise ValueError("reference path contains NaN or Inf")
    if path.shape[1] == 2:
        path = np.column_stack((path, np.zeros(len(path), dtype=np.float64)))
    keep = np.concatenate(([True], np.linalg.norm(np.diff(path[:, :2], axis=0), axis=1) > 1e-8))
    return path[keep].tolist()


def sample_reference_path(
    points: list[list[float]], mode: str, fixed_count: int, spacing_m: float
) -> list[list[float]]:
    """Select existing path vertices by arc length; never interpolate new points.

    The robot's current/start vertex is omitted and the final goal is always kept.
    This preserves collision-checked vertices returned by the Nav2 planner.
    """
    path = np.asarray(normalize_path_points(points), dtype=np.float64)
    if len(path) == 1:
        return path.tolist()
    segment_lengths = np.linalg.norm(np.diff(path[:, :2], axis=0), axis=1)
    cumulative = np.concatenate(([0.0], np.cumsum(segment_lengths)))
    total = float(cumulative[-1])
    if total < 1e-8:
        return [path[-1].tolist()]
    if mode == "fixed_count":
        count = min(max(1, int(fixed_count)), len(path) - 1)
        targets = np.linspace(total / count, total, count)
    elif mode == "spacing":
        if spacing_m <= 0:
            raise ValueError("spacing_m must be positive")
        if total < spacing_m:
            return [path[-1].tolist()]
        targets = np.asarray(np.arange(spacing_m, total, spacing_m).tolist() + [total])
    else:
        raise ValueError(f"unsupported sampling mode: {mode}")

    indices: list[int] = []
    for target_index, distance in enumerate(targets):
        remaining = len(targets) - target_index - 1
        lower = indices[-1] + 1 if indices else 1
        upper = len(path) - 1 - remaining
        if lower > upper:
            continue
        candidates = np.arange(lower, upper + 1)
        nearest = int(candidates[np.argmin(np.abs(cumulative[candidates] - float(distance)))])
        indices.append(nearest)
    if not indices or indices[-1] != len(path) - 1:
        indices.append(len(path) - 1)
    return path[indices].tolist()
