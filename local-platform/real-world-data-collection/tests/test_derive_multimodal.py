"""Offline contract tests with fake ROS, images and encoders (no ROS required)."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest

from derive_multimodal import (
    BagSpec, FrameClock, Options, bag_spec, camera_label, data_row,
    derive_session, input_identity, json_value, topic_role,
)
from video_timing import infer_video_timing


NS_PER_S = 1_000_000_000


def header(stamp=2 * NS_PER_S, frame="map"):
    return NS(stamp=NS(sec=stamp // NS_PER_S, nanosec=stamp % NS_PER_S), frame_id=frame)


def pose():
    return NS(position=NS(x=1.25, y=-2.0, z=0.5), orientation=NS(x=0.0, y=0.0, z=0.5, w=0.866))


def odom(stamp=2 * NS_PER_S):
    return NS(header=header(stamp), child_frame_id="base_link", pose=NS(pose=pose()),
              twist=NS(twist=NS(linear=NS(x=0.2, y=-0.1, z=0.0), angular=NS(x=0.0, y=0.0, z=0.1))))


def rgb(stamp, **kwargs):
    return NS(header=header(stamp, "camera"), encoding="bgr8", shape=(48, 64, 3), **kwargs)


def create_bag(path, storage="mcap"):
    bag = path / "raw" / "bag"
    bag.mkdir(parents=True)
    (bag / "metadata.yaml").write_text(
        "rosbag2_bagfile_information:\n  version: 5\n  storage_identifier: " + storage + "\n",
        encoding="utf-8")
    (bag / ("bag_0.mcap" if storage == "mcap" else "bag_0.db3")).write_bytes(b"untouched original bag")
    return bag


class FakeImage:
    def __init__(self, runtime, shape):
        self.shape = shape
        self.runtime = runtime
        runtime.live_images += 1
        runtime.max_live_images = max(runtime.max_live_images, runtime.live_images)

    def __del__(self):
        self.runtime.live_images -= 1


class FakeWriter:
    def __init__(self, runtime, path, fps, size):
        self.runtime = runtime
        self.path = path
        self.fps = fps
        self.size = size
        self.count = 0
        self.released = False
        self.handle = path.open("wb")

    def write(self, frame):
        if self.runtime.write_failure:
            raise RuntimeError("encoder failed")
        self.handle.write(b"frame")
        self.count += 1

    def release(self):
        self.released = True
        self.handle.close()


class FakeRuntime:
    def __init__(self, types, rows):
        self.types = types
        self.rows = rows
        self.reader_count = 0
        self.live_images = 0
        self.max_live_images = 0
        self.writers = []
        self.specs = []
        self.write_failure = False
        self.reader_failure = None
        self.mutate_after_pass = None

    def topic_types(self, spec):
        self.specs.append(spec)
        return self.types

    def messages(self, spec):
        self.specs.append(spec)
        self.reader_count += 1
        for index, row in enumerate(self.rows):
            if self.reader_failure == (self.reader_count, index):
                raise RuntimeError("reader failed halfway")
            yield row
        if self.mutate_after_pass is not None:
            self.mutate_after_pass(spec, self.reader_count)

    def deserialize(self, raw, typ):
        if isinstance(raw, Exception):
            raise raw
        return raw

    def decode_rgb(self, msg, typ):
        if getattr(msg, "broken", False):
            raise ValueError("corrupt image")
        return FakeImage(self, msg.shape)

    def decode_depth(self, msg, typ):
        if msg.encoding != "16UC1":
            raise ValueError("only original 16UC1 is exported")
        return FakeImage(self, (48, 64))

    def video_writer(self, path, fps, size):
        writer = FakeWriter(self, path, fps, size)
        self.writers.append(writer)
        return writer

    def write_depth(self, path, image):
        path.write_bytes(b"fake uint16 PNG")


class ClockTests(unittest.TestCase):
    def test_streaming_clock_matches_shared_inference_including_middle_errors(self):
        cases = [
            ([1, 2, 5, 8], [20, 25, 30, 40]),
            ([1, 0, 5, 8], [20, 25, 30, 40]),
            ([1, 7, 5, 8], [20, 25, 30, 40]),
            ([1, 1, 5, 8], [20, 25, 25, 40]),
            ([None, None, None], [20, 25, 40]),
            ([4], [30]),
            ([], []),
        ]
        for stamps, bag in cases:
            with self.subTest(stamps=stamps, bag=bag):
                clock = FrameClock()
                rows = []
                for stamp, bag_stamp in zip(stamps, bag):
                    h = stamp * NS_PER_S if stamp is not None else None
                    b = bag_stamp * NS_PER_S
                    clock.add(h, b)
                    rows.append({"timestamp_ns": h, "bag_timestamp_ns": b})
                result = clock.timing(13.0)
                expected = infer_video_timing(rows, 13.0)
                for key in ("fps", "frame_count", "timing_source", "timestamp_span_s", "duration_s"):
                    self.assertEqual(result[key], expected[key])
                self.assertEqual(bool(result["warnings"]), bool(expected["warnings"]))

    def test_large_epoch_keeps_nanosecond_precision(self):
        origin, span, count = 1_756_000_000_000_000_000, 20_432_358_144, 608
        clock = FrameClock()
        for index in range(count):
            clock.add(origin + index * span // (count - 1), origin + index * 40_000_000)
        self.assertAlmostEqual(clock.timing(15.0)["fps"], 29.7077799695, places=9)
        self.assertEqual(len(clock.first), 2)
        self.assertEqual(len(clock.last), 2)


class PrimitiveTests(unittest.TestCase):
    def test_metadata_selects_sqlite_not_hardcoded_mcap(self):
        with tempfile.TemporaryDirectory() as temp:
            session = Path(temp)
            create_bag(session, "sqlite3")
            self.assertEqual(bag_spec(session).storage_id, "sqlite3")
            (session / "raw/bag/metadata.yaml").write_text("storage_identifier: 'mcap'\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "no .mcap"):
                bag_spec(session)

    def test_recording_without_finalized_metadata_and_wal_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            session = Path(temp)
            bag = create_bag(session, "sqlite3")
            (bag / "bag_0.db3-wal").write_bytes(b"pending writes")
            with self.assertRaisesRegex(ValueError, "WAL"):
                bag_spec(session)
            (bag / "metadata.yaml").unlink()
            with self.assertRaisesRegex(ValueError, "stopped bag"):
                bag_spec(session)

    def test_camera_roles_do_not_invent_numbered_wrist_extrinsics(self):
        self.assertEqual(camera_label("/left_wrist/color/image_raw"), "left_wrist")
        self.assertEqual(camera_label("/right_hand/color/image_raw/compressed"), "right_wrist")
        self.assertNotIn(camera_label("/camera1/usb_cam1/image_raw/image_compressed"), {"left_wrist", "right_wrist"})
        self.assertEqual(topic_role("/image", "sensor_msgs/msg/Image", NS(encoding="16UC1")), "depth")
        self.assertEqual(topic_role("/tracked_pose", "geometry_msgs/msg/PoseStamped"), "trajectory")

    def test_rows_use_bag_clock_and_preserve_joint_and_command_semantics(self):
        joint = NS(header=header(99 * NS_PER_S, "arm"), name=["j1", "j2"],
                   position=[0.1, 0.2], velocity=[], effort=[3.4, 4.5])
        row = data_row("/left_arm/joint_states", "sensor_msgs/msg/JointState", "joints", joint, 3 * NS_PER_S, NS_PER_S)
        self.assertEqual(row["t"], 2.0)
        self.assertEqual(row["header_timestamp_ns"], 99 * NS_PER_S)
        self.assertEqual(row["time_ns"], 3 * NS_PER_S)
        self.assertEqual(row["velocity"], [])
        self.assertEqual(row["effort"], [3.4, 4.5])
        self.assertEqual(row["measurement_kind"], "measured")
        command = NS(layout=NS(dim=[NS(label="arm", size=2, stride=2)], data_offset=0), data=[0.7, -0.2])
        row = data_row("/left_controller/commands", "std_msgs/msg/Float64MultiArray", "commands", command, 3 * NS_PER_S, NS_PER_S)
        self.assertEqual(row["data"]["layout"]["dim"][0]["stride"], 2)
        self.assertEqual(row["data"]["data"], [0.7, -0.2])
        self.assertEqual(row["measurement_kind"], "command")
        self.assertIsNone(row["header_timestamp_ns"])

    def test_control_topic_semantics_override_jointstate_and_posestamped_types(self):
        cases = {
            ("/x2robot/action/arm1", "sensor_msgs/msg/JointState"): "commands",
            ("/x2robot/action/arm2", "sensor_msgs/msg/JointState"): "commands",
            ("/left_arm/joint_states", "sensor_msgs/msg/JointState"): "joints",
            ("/right_gripper/joint_states", "sensor_msgs/msg/JointState"): "joints",
            ("/action_chunk", "trajectory_msgs/msg/JointTrajectory"): "commands",
            ("/whole_body/action_chunk", "trajectory_msgs/msg/JointTrajectory"): "commands",
            ("/left_arm_cartesian_controller/pose_cmd", "geometry_msgs/msg/PoseStamped"): "commands",
            ("/right_arm_cartesian_controller/pose_cmd", "protocol/msg/CustomPoseStamped"): "commands",
            ("/left_arm/end_pose", "geometry_msgs/msg/PoseStamped"): "poses",
            ("/whole_body/left_arm/end_pose", "geometry_msgs/msg/PoseStamped"): "poses",
            ("/tracked_pose", "geometry_msgs/msg/PoseStamped"): "trajectory",
            ("/x2robot/action/arm1/feedback", "custom_msgs/msg/Feedback"): "raw_only",
        }
        for (topic, typ), expected in cases.items():
            with self.subTest(topic=topic, typ=typ):
                self.assertEqual(topic_role(topic, typ), expected)

    def test_json_preserves_nonfinite_markers_and_ros_slot_fields(self):
        class ROSSlots:
            __slots__ = ("_value",)

            @property
            def value(self):
                return float("nan")

            def get_fields_and_field_types(self):
                return {"value": "double"}

        self.assertEqual(json_value(ROSSlots()), {"value": "nan"})


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = Path(self.temp.name)
        self.bag = create_bag(self.session)
        (self.session / "episode.json").write_text('{"original": true}', encoding="utf-8")

    def read_rows(self, relative):
        return [json.loads(line) for line in (self.session / relative).read_text(encoding="utf-8").splitlines()]

    def test_all_modalities_two_pass_streaming_and_source_preserved(self):
        types = {
            "/camera_head_front/color/image_raw/compressed": "sensor_msgs/msg/CompressedImage",
            "/camera_chassis_front/color/image_raw": "sensor_msgs/msg/Image",
            "/camera_chest_front/color/image_raw": "sensor_msgs/msg/Image",
            "/left_wrist/image_raw": "sensor_msgs/msg/Image",
            "/right_wrist/image_raw/compressed": "sensor_msgs/msg/CompressedImage",
            "/camera_head_front/depth/image_raw": "sensor_msgs/msg/Image",
            "/odom": "nav_msgs/msg/Odometry", "/tracked_pose": "geometry_msgs/msg/PoseStamped",
            "/left_arm/joint_states": "sensor_msgs/msg/JointState", "/right_arm/joint_states": "sensor_msgs/msg/JointState",
            "/left_gripper/joint_states": "sensor_msgs/msg/JointState", "/right_gripper/joint_states": "sensor_msgs/msg/JointState",
            "/left_arm/end_pose": "geometry_msgs/msg/PoseStamped",
            "/controller/commands": "std_msgs/msg/Float64MultiArray",
            "/controller/joint_trajectory": "trajectory_msgs/msg/JointTrajectory",
            "/tf": "tf2_msgs/msg/TFMessage", "/camera/camera_info": "sensor_msgs/msg/CameraInfo",
            "/custom/status": "custom_msgs/msg/Unknown",
        }
        rows = [("/odom", odom(), 2 * NS_PER_S)]
        rgb_topics = [topic for topic, typ in types.items() if topic_role(topic, typ).endswith("_rgb")]
        for index in range(200):
            for topic in rgb_topics:
                rows.append((topic, rgb(10 * NS_PER_S + index * 40_000_000), 3 * NS_PER_S + index * 50_000_000))
        rows.extend([
            ("/camera_head_front/depth/image_raw", NS(header=header(), encoding="16UC1"), 2 * NS_PER_S),
            ("/tracked_pose", NS(header=header(), pose=pose()), 2 * NS_PER_S),
            ("/left_arm/end_pose", NS(header=header(), pose=pose()), 3 * NS_PER_S),
            ("/controller/commands", NS(layout=NS(dim=[], data_offset=0), data=[0.5, -0.5]), 3 * NS_PER_S),
            ("/controller/joint_trajectory", NS(header=header(), joint_names=["j1"], points=[NS(positions=[1.0], velocities=[0.1], effort=[0.2], time_from_start=NS(sec=1, nanosec=3))]), 3 * NS_PER_S),
            ("/tf", NS(transforms=[NS(header=header(), child_frame_id="base", transform=NS(translation=NS(x=1, y=2, z=3)))]), 3 * NS_PER_S),
            ("/camera/camera_info", NS(header=header(), k=[1.0] * 9, d=[0.1]), 3 * NS_PER_S),
            # Earliest bag timestamp deliberately appears last, with no usable header.
            ("/custom/status", RuntimeError("custom ROS type is not installed"), NS_PER_S),
        ])
        for topic in types:
            if "joint_states" in topic:
                rows.append((topic, NS(header=header(), name=["j1"], position=[0.5], velocity=[0.1], effort=[0.2]), 3 * NS_PER_S))
        source_before = input_identity(BagSpec(self.bag, "mcap"))
        runtime = FakeRuntime(types, rows)
        result = derive_session(self.session, runtime=runtime)
        self.assertEqual(runtime.reader_count, 2)
        self.assertEqual(result["time_origin_ns"], NS_PER_S)
        self.assertEqual(len(result["videos"]), 5)
        for video in result["videos"]:
            self.assertEqual(video["frame_count"], 200)
            self.assertEqual(video["fps"], 25.0)
            self.assertEqual(video["duration_s"], 8.0)
            self.assertEqual(video["start_offset_s"], 2.0)
            self.assertEqual(video["codec"], "mp4v")
        self.assertEqual(result["trajectory"]["count"], 2)
        self.assertEqual(result["joints"]["count"], 4)
        self.assertEqual(result["poses"]["count"], 1)
        self.assertEqual(result["commands"]["count"], 2)
        self.assertEqual(result["tf"]["count"], 1)
        self.assertEqual(result["camera_info"]["count"], 1)
        self.assertEqual(result["depth"]["count"], 0)
        self.assertEqual(result["availability"]["depth"], "present")
        custom = next(item for item in result["topics"] if item["topic"] == "/custom/status")
        self.assertEqual(custom["status"], "unknown")
        self.assertEqual(custom["deserialize_errors"], 1)
        self.assertTrue(any("custom ROS type" in text for text in result["warnings"]))
        commands = self.read_rows(result["commands"]["path"])
        self.assertEqual(commands[1]["data"]["points"][0]["time_from_start"]["nanosec"], 3)
        trajectory = self.read_rows(result["trajectory"]["path"])
        self.assertEqual(trajectory[0]["vx"], 0.2)
        self.assertIsNone(trajectory[1]["vx"])
        self.assertEqual(len(self.read_rows(result["frames"]["path"])), 1000)
        self.assertLessEqual(runtime.max_live_images, 1)
        self.assertEqual(runtime.live_images, 0)
        self.assertTrue(all(writer.released for writer in runtime.writers))
        self.assertEqual(source_before, input_identity(BagSpec(self.bag, "mcap")))
        self.assertEqual((self.session / "episode.json").read_text(), '{"original": true}')
        self.assertTrue((self.session / "derived/multimodal.json").is_file())

    def test_no_downsampling_of_joint_measurements(self):
        topic = "/left_arm/joint_states"
        rows = [(topic, NS(header=header(), name=["j1"], position=[index], velocity=[], effort=[]), NS_PER_S + index) for index in range(1001)]
        result = derive_session(self.session, runtime=FakeRuntime({topic: "sensor_msgs/msg/JointState"}, rows))
        self.assertEqual(result["joints"]["count"], 1001)
        self.assertEqual(len(self.read_rows(result["joints"]["path"])), 1001)
        self.assertEqual(result["availability"]["head_rgb"], "absent")

    def test_action_jointstate_and_pose_targets_only_enter_commands_jsonl(self):
        types = {
            "/x2robot/action/arm1": "sensor_msgs/msg/JointState",
            "/x2robot/action/arm2": "sensor_msgs/msg/JointState",
            "/left_arm/joint_states": "sensor_msgs/msg/JointState",
            "/left_arm_cartesian_controller/pose_cmd": "geometry_msgs/msg/PoseStamped",
            "/whole_body/left_arm/end_pose": "geometry_msgs/msg/PoseStamped",
            "/action_chunk": "trajectory_msgs/msg/JointTrajectory",
        }
        rows = []
        for topic, typ in types.items():
            if typ == "sensor_msgs/msg/JointState":
                msg = NS(header=header(), name=["j1"], position=[0.7], velocity=[0.2], effort=[0.1])
            elif typ == "geometry_msgs/msg/PoseStamped":
                msg = NS(header=header(), pose=pose())
            else:
                msg = NS(header=header(), joint_names=["j1"], points=[NS(positions=[0.9], time_from_start=NS(sec=1, nanosec=0))])
            rows.append((topic, msg, NS_PER_S))
        result = derive_session(self.session, runtime=FakeRuntime(types, rows))
        self.assertEqual(result["commands"]["count"], 4)
        self.assertEqual(result["joints"]["count"], 1)
        self.assertEqual(result["poses"]["count"], 1)
        commands = self.read_rows(result["commands"]["path"])
        self.assertTrue(all(row["measurement_kind"] == "command" for row in commands))
        self.assertEqual(commands[0]["data"]["position"], [0.7])
        self.assertEqual(commands[2]["data"]["pose"]["position"]["x"], 1.25)
        self.assertEqual(commands[3]["data"]["points"][0]["positions"], [0.9])
        self.assertEqual(self.read_rows(result["joints"]["path"])[0]["topic"], "/left_arm/joint_states")
        self.assertEqual(self.read_rows(result["poses"]["path"])[0]["topic"], "/whole_body/left_arm/end_pose")

    def test_partial_bad_frames_are_explicit_and_do_not_distort_fps(self):
        topic = "/camera_head_front/color/image_raw"
        rows = [(topic, rgb(NS_PER_S), 5 * NS_PER_S),
                (topic, rgb(2 * NS_PER_S, broken=True), 6 * NS_PER_S),
                (topic, rgb(3 * NS_PER_S), 7 * NS_PER_S)]
        result = derive_session(self.session, runtime=FakeRuntime({topic: "sensor_msgs/msg/Image"}, rows))
        video = result["videos"][0]
        self.assertEqual(video["frame_count"], 2)
        self.assertEqual(video["fps"], 0.5)
        self.assertEqual(result["availability"]["head_rgb"], "partial")
        self.assertEqual(result["topics"][0]["image_decode_errors"], 1)

    def test_all_undecodable_rgb_is_unknown_not_absent(self):
        topic = "/camera_head_front/color/image_raw"
        result = derive_session(self.session, runtime=FakeRuntime({topic: "sensor_msgs/msg/Image"}, [(topic, rgb(NS_PER_S, broken=True), NS_PER_S)]))
        self.assertEqual(result["availability"]["head_rgb"], "unknown")
        self.assertEqual(result["videos"], [])

    def test_custom_end_pose_and_unassigned_usb_cameras_are_unknown(self):
        topic = "/left_arm/end_pose"
        camera = "/camera1/usb_cam1/image_raw/image_compressed"
        runtime = FakeRuntime({topic: "protocol/msg/CustomPoseStamped", camera: "sensor_msgs/msg/CompressedImage"},
                              [(topic, NS(data=[1, 2, 3]), NS_PER_S), (camera, rgb(NS_PER_S), NS_PER_S)])
        result = derive_session(self.session, runtime=runtime)
        self.assertEqual(result["availability"]["poses"], "unknown")
        self.assertEqual(result["availability"]["left_wrist_rgb"], "unknown")
        self.assertEqual(result["availability"]["right_wrist_rgb"], "unknown")
        self.assertEqual(result["poses"]["count"], 0)
        self.assertTrue(any("no poses converter" in warning for warning in result["warnings"]))

    def test_depth_keyframes_are_opt_in_bounded_and_no_float_truth_conversion(self):
        topic = "/camera_head_front/depth/image_raw"
        other = "/camera_chassis_front/depth/image_raw"
        rows = [(topic, NS(header=header(), encoding="16UC1"), index * NS_PER_S) for index in range(1, 20)]
        rows += [(other, NS(header=header(), encoding="32FC1"), NS_PER_S)]
        runtime = FakeRuntime({topic: "sensor_msgs/msg/Image", other: "sensor_msgs/msg/Image"}, rows)
        result = derive_session(self.session, Options(depth_keyframe_interval_s=2.0, depth_max_frames=3), runtime)
        depth_rows = self.read_rows(result["depth"]["path"])
        self.assertEqual([row["t"] for row in depth_rows], [0, 2, 4])
        self.assertEqual(result["depth"]["count"], 3)
        self.assertTrue(all(row["encoding"] == "16UC1" and row["lossless"] for row in depth_rows))
        self.assertTrue(any("only original 16UC1" in warning for warning in result["warnings"]))
        self.assertEqual(runtime.max_live_images, 1)

    def test_sqlite_runtime_receives_correct_storage(self):
        with tempfile.TemporaryDirectory() as temp:
            session = Path(temp)
            create_bag(session, "sqlite3")
            runtime = FakeRuntime({"/odom": "nav_msgs/msg/Odometry"}, [("/odom", odom(), NS_PER_S)])
            derive_session(session, runtime=runtime)
            self.assertTrue(all(spec.storage_id == "sqlite3" for spec in runtime.specs))

    def test_successful_retry_is_idempotent_and_does_not_open_ros(self):
        runtime = FakeRuntime({"/odom": "nav_msgs/msg/Odometry"}, [("/odom", odom(), NS_PER_S)])
        first = derive_session(self.session, runtime=runtime)
        before = {path.relative_to(self.session): (path.read_bytes(), path.stat().st_mtime_ns) for path in self.session.rglob("*") if path.is_file() and path.name != ".multimodal.lock"}
        second = derive_session(self.session, runtime=object())
        self.assertEqual(first, second)
        after = {path.relative_to(self.session): (path.read_bytes(), path.stat().st_mtime_ns) for path in self.session.rglob("*") if path.is_file() and path.name != ".multimodal.lock"}
        self.assertEqual(before, after)

    def test_changed_source_does_not_overwrite_completed_output(self):
        runtime = FakeRuntime({"/odom": "nav_msgs/msg/Odometry"}, [("/odom", odom(), NS_PER_S)])
        derive_session(self.session, runtime=runtime)
        manifest_path = self.session / "derived/multimodal.json"
        before = manifest_path.read_bytes()
        qc = (self.session / "derived/multimodal_qc.json").read_bytes()
        (self.bag / "bag_0.mcap").write_bytes(b"source externally changed")
        with self.assertRaisesRegex(RuntimeError, "identity changed"):
            derive_session(self.session, runtime=runtime)
        self.assertEqual(before, manifest_path.read_bytes())
        self.assertEqual(qc, (self.session / "derived/multimodal_qc.json").read_bytes())

    def test_missing_completed_artifact_is_not_reported_as_success(self):
        runtime = FakeRuntime({"/odom": "nav_msgs/msg/Odometry"}, [("/odom", odom(), NS_PER_S)])
        derive_session(self.session, runtime=runtime)
        (self.session / "derived/trajectory.jsonl").unlink()
        with self.assertRaisesRegex(RuntimeError, "artifact missing"):
            derive_session(self.session, runtime=runtime)

    def test_encoder_failure_leaves_no_completion_manifest_and_releases_writer(self):
        topic = "/camera_head_front/color/image_raw"
        runtime = FakeRuntime({topic: "sensor_msgs/msg/Image"}, [(topic, rgb(NS_PER_S), NS_PER_S)])
        runtime.write_failure = True
        with self.assertRaisesRegex(RuntimeError, "encoder failed"):
            derive_session(self.session, runtime=runtime)
        self.assertFalse((self.session / "derived/multimodal.json").exists())
        self.assertEqual(json.loads((self.session / "derived/multimodal_qc.json").read_text())["status"], "failed")
        self.assertTrue(runtime.writers[0].released)
        runtime.write_failure = False
        self.assertEqual(derive_session(self.session, runtime=runtime)["videos"][0]["frame_count"], 1)

    def test_reader_failure_is_unknown_not_absent_and_has_no_complete_marker(self):
        runtime = FakeRuntime({"/odom": "nav_msgs/msg/Odometry"}, [("/odom", odom(), NS_PER_S)])
        runtime.reader_failure = (1, 0)
        with self.assertRaisesRegex(RuntimeError, "reader failed"):
            derive_session(self.session, runtime=runtime)
        qc = json.loads((self.session / "derived/multimodal_qc.json").read_text())
        self.assertEqual(qc["availability"]["trajectory"], "unknown")
        self.assertFalse((self.session / "derived/multimodal.json").exists())

    def test_changed_bag_during_scan_is_rejected(self):
        runtime = FakeRuntime({"/odom": "nav_msgs/msg/Odometry"}, [("/odom", odom(), NS_PER_S)])
        runtime.mutate_after_pass = lambda spec, pass_id: (spec.path / "bag_0.mcap").write_bytes(b"grew while recording")
        with self.assertRaisesRegex(RuntimeError, "changed during timing"):
            derive_session(self.session, runtime=runtime)
        self.assertFalse((self.session / "derived/multimodal.json").exists())

    def test_empty_bag_is_not_completed(self):
        with self.assertRaisesRegex(RuntimeError, "no messages"):
            derive_session(self.session, runtime=FakeRuntime({}, []))
        self.assertFalse((self.session / "derived/multimodal.json").exists())


if __name__ == "__main__":
    unittest.main()
