"""Portable deployment smoke tests. No robot, network or OSS account required."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from qc_registered_robot_source import imported_rows, registered_robots
from qc_runtime import object_key


class ServiceConfigurationTests(unittest.TestCase):
    def test_only_ready_records_from_registered_robot_are_imported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            row = {"robot_id": "ex002_example", "source_date": "2026-01-01",
                   "id": "recording1", "status": "ready"}
            catalog = root / "catalog.json"
            catalog.write_text(json.dumps({
                "schema": "vln-registered-robot-catalog/1",
                "robot_id": row["robot_id"],
                "sessions": [row, dict(row, id="incomplete", status="pending"),
                             dict(row, id="../unsafe"), dict(row, robot_id="different")],
            }))
            robot = {"robot_id": row["robot_id"], "host": "recorder.example", "model": "EX002"}
            registry = root / "robots.json"
            registry.write_text(json.dumps({"robots": [dict(robot, catalog=str(catalog))]}))
            with patch.dict(os.environ, VLN_QC_ROBOTS_FILE=str(registry)):
                self.assertEqual(registered_robots(), [robot])
                self.assertEqual(imported_rows(), [row])

    def test_oss_prefix_is_shared_by_cache_and_uploader(self):
        relative = Path("vln-episodes-ex002") / "PointNav" / "ready.json"
        for prefix, expected in (("/team/episodes/", "team/episodes/"), ("", "")):
            with self.subTest(prefix=prefix), patch.dict(os.environ, VLN_QC_OSS_PREFIX=prefix):
                self.assertEqual(object_key(relative), expected + relative.as_posix())


if __name__ == "__main__":
    unittest.main()
