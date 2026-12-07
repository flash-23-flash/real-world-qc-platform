"""Offline selective/timed recording contracts; never accesses a robot."""
from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import web_recorder as web
import recorder_storage as storage
from recorder_topics import GROUPS, NAVIGATION_GROUPS, build_catalog, classify_topic, validate_selection
from test_recorder import FakeProcess, FakePublisher, bag_fixture, stop_fake


class CategoriesTests(unittest.TestCase):
    def test_default_catalog_includes_manipulation_and_wrist_images(self):
        rows = build_catalog(web.parse_topics(web.DEFAULT_CONFIG.read_text(encoding="utf-8")))
        selected = {row["topic"] for row in rows if row["selected"]}
        for name in ("/camera1/usb_cam1/image_raw/image_compressed", "/camera3/usb_cam3/image_raw/image_compressed",
                     "/left_arm/joint_states", "/right_arm/end_pose", "/left_gripper/joint_states",
                     "/joint_states", "/x2robot/action/arm1", "/action_chunk", "/x2robot/action_chunk"):
            self.assertIn(name, selected)
        for name in ("/head/joint_states", "/lift/joint_states", "/tf", "/tf_static", "/odom", "/tracked_pose",
                     "/camera_head_front/depth/image_raw", "/camera_chassis_front/color/image_raw/compressed",
                     "/camera_chest_front/color/image_raw/compressed", "/livox/lidar", "/livox/imu",
                     "/chassis/cmd_vel", "/trajectory_chunk", "/instruction_data"):
            self.assertIn(name, selected)

    def test_wrist_camera_info_stays_with_wrist_selection(self):
        self.assertEqual(classify_topic("/wrist_left/camera_info", "sensor_msgs/msg/CameraInfo"), "wrist_rgb")

    def test_validation_rejects_empty_unknown_and_invalid_duration(self):
        for groups, duration in (([], 0), (["bogus"], 0), ("nav_rgb", 0), (["nav_rgb"], -1),
                                 (["nav_rgb"], float("nan")), (["nav_rgb"], float("inf")),
                                 (["nav_rgb"], True), (["nav_rgb"], "1200"), (["nav_rgb"], 86401)):
            with self.subTest(groups=groups, duration=duration), self.assertRaises(RuntimeError):
                validate_selection(groups, duration)


class SelectionLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patchers = [patch.object(web, "load_ros_env", return_value={}), patch.object(web, "TaskPublisher", FakePublisher),
                         patch.object(storage.shutil, "disk_usage", return_value=SimpleNamespace(
                             free=100 * storage.GB, total=500 * storage.GB, used=400 * storage.GB)),
                         patch.dict(os.environ, {"VLN_RECORDING_MOUNT": "", "VLN_RECORDING_FS_UUID": ""}),
                         patch.object(web.time, "sleep"), patch.object(web, "signal_process", stop_fake),
                         patch.object(web.subprocess, "Popen", side_effect=self.spawn)]
        for item in self.patchers:
            item.start()
        self.processes = []
        self.commands = []
        self.app = web.RecorderApp(web.DEFAULT_CONFIG, self.root / "recordings", self.root, self.root / "no-task.json")

    def tearDown(self):
        self.app.shutdown()
        for item in reversed(self.patchers):
            item.stop()
        self.temp.cleanup()

    def spawn(self, command, **kwargs):
        self.commands.append(command)
        bag_fixture(Path(command[command.index("-o") + 1]))
        proc = FakeProcess()
        self.processes.append(proc)
        return proc

    def start(self):
        self.app.state["phase"] = "verified"
        return self.app.start_record("nav_capacity", "导航话题容量测试；无运动控制", [])

    def test_default_catalog_navigation_and_selected_groups_persist(self):
        status = self.app.snapshot()
        self.assertEqual(status["selection"]["groups"], NAVIGATION_GROUPS)
        self.assertEqual(status["selection"]["mode"], "selected")
        self.app.apply_selection(NAVIGATION_GROUPS, 1200)
        self.start()
        episode = json.loads((self.app.session / "episode.json").read_text(encoding="utf-8"))
        command = json.loads((self.app.session / "recording_command.json").read_text(encoding="utf-8"))
        self.assertEqual(episode["topic_selection"], command["topic_selection"])
        self.assertEqual(episode["duration_limit_seconds"], 1200)
        self.assertNotIn("-a", self.commands[0])
        self.assertIn("/joint_states", self.commands[0])
        self.assertIn("/camera1/usb_cam1/image_raw/image_compressed", self.commands[0])
        self.assertIn("/head/joint_states", self.commands[0])

    def test_explicit_selection_overrides_legacy_all_topics(self):
        self.app.all_topics = True
        self.app.apply_selection(NAVIGATION_GROUPS, 1200)
        self.start()
        self.assertFalse(self.app.all_topics)
        self.assertNotIn("-a", self.commands[0])

    def test_edit_invalidates_previous_verification(self):
        self.app.state["phase"] = "verified"
        for row in self.app.state["topics"]:
            row.update(status="ok", present=True)
        status = self.app.apply_selection(["nav_rgb", "wrist_rgb"], 300)
        self.assertEqual(status["phase"], "idle")
        self.assertTrue(all(row["status"] in {"pending", "excluded"} for row in status["topics"]))
        self.assertTrue(all("present" not in row for row in status["topics"]))
        with self.assertRaises(RuntimeError):
            self.app.start_record(instruction="not reverified")

    def test_selection_frozen_while_busy(self):
        for phase in self.app.BUSY:
            with self.subTest(phase=phase):
                self.app.state["phase"] = phase
                with self.assertRaises(RuntimeError):
                    self.app.apply_selection(["nav_rgb"], 0)
        self.app.state["phase"] = "idle"

    def test_only_selected_required_topics_verified(self):
        self.app.apply_selection(["base_localization"], 0)
        self.app.state["phase"] = "verifying"
        def verify(rows, on_ok):
            self.assertTrue(rows)
            self.assertTrue(all(row["category"] == "base_localization" for row in rows))
            return {row["topic"]: {"status": "ok", "present": True} for row in rows}
        with patch.object(web.shutil, "which", return_value="/ros2"), patch.object(web, "verify_all_rclpy", side_effect=verify):
            self.app._verify_worker()
        self.assertEqual(self.app.state["phase"], "verified")

    def test_timer_stops_only_owned_bag_and_waits_for_result(self):
        self.app.apply_selection(NAVIGATION_GROUPS, 1200)
        self.start()
        with patch.object(self.app, "_storage_telemetry", return_value={"disk": {}, "recording": {"active": True}}), \
             patch.object(web.time, "monotonic", return_value=self.app.record_started_mono + 1200.1):
            self.app._monitor_once()
        self.assertEqual(self.app.state["phase"], "awaiting_result")
        self.assertEqual(self.app.episode["termination_reason"], "duration_limit")
        self.assertIsNone(self.app.episode["task_success"])
        self.assertFalse((self.app.session / "LOCAL_READY").exists())
        self.assertEqual(self.processes[0].signals, [signal.SIGINT])
        self.app.stop_record(task_result="unknown", result_reason="20分钟容量测试，没有执行导航成功评估")
        self.assertTrue((self.app.session / "LOCAL_READY").exists())
        self.assertEqual(self.app.episode["termination_reason"], "duration_limit")
        self.assertIsNone(self.app.episode["task_success"])

    def test_no_timer_does_not_stop(self):
        self.app.apply_selection(NAVIGATION_GROUPS, 0)
        self.start()
        with patch.object(self.app, "_storage_telemetry", return_value={"disk": {}, "recording": {"active": True}}):
            self.app._monitor_once()
        self.assertEqual(self.app.state["phase"], "recording")
        self.assertEqual(self.processes[0].signals, [])

    def test_metadata_only_rejected(self):
        with self.assertRaises(RuntimeError):
            self.app.apply_selection(["task_metadata"], 1200)

    def test_no_unresolved_auto_topic_in_command(self):
        self.app.apply_selection(NAVIGATION_GROUPS, 0)
        self.start()
        self.assertNotIn("/trajectory_chunk", self.commands[0])
        self.assertIn("/camera_head_front/depth/image_raw", self.commands[0])


if __name__ == "__main__":
    unittest.main()
