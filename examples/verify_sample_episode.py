"""Check the Episode generated from the repository's bundled MCAP recording."""
import argparse
import json
import math
from pathlib import Path

import pyarrow.parquet as pq


def verify(root):
    timestamps = pq.read_table(
        root / "data/chunk-000/episode_000000.parquet", columns=["timestamp"]
    ).column("timestamp").to_pylist()
    if len(timestamps) != 31 or any(
        not math.isclose(actual, frame / 5, abs_tol=1e-5)
        for frame, actual in enumerate(timestamps)
    ):
        raise ValueError("Expected 31 frames at 5 Hz from 0 to 6 seconds.")
    paths = pq.read_table(
        root / "meta/reference_paths.parquet",
        columns=["reference_path_length_m", "reference_path_num_points"],
    ).to_pylist()
    if (len(paths) != 1 or paths[0]["reference_path_num_points"] != 31
            or not math.isclose(paths[0]["reference_path_length_m"], 12.0, abs_tol=1e-4)):
        raise ValueError("Expected one 12 m reference path with 31 points.")
    report = json.loads((root / "qc/report.json").read_text(encoding="utf-8"))
    info = json.loads((root / "meta/info.json").read_text(encoding="utf-8"))
    if (info["total_frames"] != 31 or info["fps"] != 5 or report["frame_count"] != 31
            or report["quality"]["dropped_frames"] != 0):
        raise ValueError("Episode metadata or conversion quality differs from the sample.")
    print("PASS | 31 frames | 5 Hz | 0.0 - 6.0 s | 12.0 m | 0 dropped frames")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("episode", type=Path, help="output directory of mcap_to_internnav.py")
    verify(parser.parse_args().episode)
