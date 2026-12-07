"""ROS-independent timing calculations for decoded video frame records."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence


CFR_NOTE = (
    "Constant-frame-rate (CFR) approximation: inferred FPS uses the first-to-last "
    "average; individual timestamp gaps are not reproduced (not VFR). Encoded duration "
    "is frame_count / fps, including the final frame interval."
)


def _timestamps(rows: Sequence[Mapping], field: str) -> tuple[list[int], str | None]:
    values = []
    for index, row in enumerate(rows):
        value = row.get(field)
        if isinstance(value, bool) or not isinstance(value, int):
            return [], f"{field} is missing or not an integer at frame {index}"
        if value <= 0:
            return [], f"{field} is non-positive at frame {index}"
        if values and value <= values[-1]:
            return [], f"{field} is not strictly increasing at frame {index}"
        values.append(value)
    return values, None


def infer_video_timing(rows: Sequence[Mapping], fallback_fps: float = 15.0) -> dict:
    """Infer CFR timing without dropping/reordering any indexed decoded frames.

    A clock is usable only if all frames have positive, strictly increasing
    integer nanoseconds. Header timestamps take precedence over bag timestamps.
    A fallback always carries an explicit warning, including for short streams.
    """
    if isinstance(fallback_fps, bool):
        raise ValueError("fallback_fps must be finite and positive")
    try:
        fallback_fps = float(fallback_fps)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("fallback_fps must be finite and positive") from exc
    if not math.isfinite(fallback_fps) or fallback_fps <= 0:
        raise ValueError("fallback_fps must be finite and positive")

    count = len(rows)
    timing = {
        "frame_count": count,
        "fps": fallback_fps,
        "timing_source": "fallback",
        "timestamp_span_s": None,
        "duration_s": count / fallback_fps,
        "timing_mode": "constant_frame_rate",
        "warnings": [],
        "note": CFR_NOTE,
    }
    if count < 2:
        timing["warnings"].append(
            f"Only {count} decoded frame(s); cannot infer a timestamp span. "
            f"Using fallback {fallback_fps:g} fps; recorded timing is unavailable."
        )
        return timing

    reasons = []
    for field in ("timestamp_ns", "bag_timestamp_ns"):
        timestamps, reason = _timestamps(rows, field)
        if reason:
            reasons.append(reason)
            continue
        span_ns = timestamps[-1] - timestamps[0]
        fps = (count - 1) * 1_000_000_000 / span_ns
        timing.update({
            "fps": fps,
            "timing_source": field,
            "timestamp_span_s": span_ns / 1_000_000_000,
            "duration_s": count / fps,
        })
        if reasons:
            timing["warnings"].append(
                f"Header timing unusable ({'; '.join(reasons)}); using bag_timestamp_ns."
            )
        return timing

    timing["warnings"].append(
        f"No usable frame clock ({'; '.join(reasons)}). "
        f"Using fallback {fallback_fps:g} fps; recorded timing is unavailable."
    )
    return timing
