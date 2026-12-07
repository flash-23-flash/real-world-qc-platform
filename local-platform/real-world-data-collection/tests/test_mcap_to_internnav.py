"""Real ROS2 MCAP integration tests for the pinned InternNav adapter."""
from argparse import Namespace
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from PIL import Image
from mcap_ros2.writer import Writer

import mcap_to_internnav as adapter
from internnav_validation import validate_export
from internnav_upstream import upstream
from test_mcap_to_episode import HEADER, COMPRESSED_IMAGE, CAMERA_INFO, TWIST, _stamp


GEOMETRY = """
================================================================================
MSG: geometry_msgs/Vector3
float64 x
float64 y
float64 z
================================================================================
MSG: geometry_msgs/Quaternion
float64 x
float64 y
float64 z
float64 w
"""
ODOMETRY = """std_msgs/Header header
string child_frame_id
geometry_msgs/PoseWithCovariance pose
geometry_msgs/TwistWithCovariance twist
================================================================================
MSG: geometry_msgs/PoseWithCovariance
geometry_msgs/Pose pose
float64[36] covariance
================================================================================
MSG: geometry_msgs/Pose
geometry_msgs/Point position
geometry_msgs/Quaternion orientation
================================================================================
MSG: geometry_msgs/Point
float64 x
float64 y
float64 z
================================================================================
MSG: geometry_msgs/TwistWithCovariance
geometry_msgs/Twist twist
float64[36] covariance
================================================================================
MSG: geometry_msgs/Twist
geometry_msgs/Vector3 linear
geometry_msgs/Vector3 angular
""" + GEOMETRY + HEADER
TF = """geometry_msgs/TransformStamped[] transforms
================================================================================
MSG: geometry_msgs/TransformStamped
std_msgs/Header header
string child_frame_id
geometry_msgs/Transform transform
================================================================================
MSG: geometry_msgs/Transform
geometry_msgs/Vector3 translation
geometry_msgs/Quaternion rotation
""" + GEOMETRY + HEADER
RAW_IMAGE = """std_msgs/Header header
uint32 height
uint32 width
string encoding
uint8 is_bigendian
uint32 step
uint8[] data
""" + HEADER

ORIGIN = 1_700_000_000_000_000_000
RGB_NAME = "camera_chassis_front_color_optical_frame"
HEAD_NAME = "camera_head_front_color_optical_frame"
DEPTH_MM = np.array([[1000, 1500, 2000, 2500], [3000, 3500, 4000, 4500],
                     [5000, 5500, 6000, 6500]], dtype=np.uint16)


def make_session(root, *, stationary=False, head=False, wrists=False, depth_encoding="16UC1", duration=1.0,
                 depth_offset_ms=0):
    session = root / "session"
    bag = session / "raw/bag"
    bag.mkdir(parents=True)
    source_meta = {"episode_id": "synthetic_real_ros2", "task_type": "PointNav",
                   "instruction": "original navigation", "robot_id": "fixture-ex001",
                   "recording_status": "completed"}
    (session / "episode.json").write_text(json.dumps(source_meta), encoding="utf-8")
    cameras = ["camera_chassis_front"] + (["camera_head_front"] if head else [])
    image_bytes = {}
    with Writer(str(bag / "fixture.mcap")) as writer:
        rgb_schema = writer.register_msgdef("sensor_msgs/msg/CompressedImage", COMPRESSED_IMAGE)
        depth_schema = writer.register_msgdef("sensor_msgs/msg/Image", RAW_IMAGE)
        info_schema = writer.register_msgdef("sensor_msgs/msg/CameraInfo", CAMERA_INFO)
        odom_schema = writer.register_msgdef("nav_msgs/msg/Odometry", ODOMETRY)
        tf_schema = writer.register_msgdef("tf2_msgs/msg/TFMessage", TF)
        twist_schema = writer.register_msgdef("geometry_msgs/msg/Twist", TWIST)
        zero = ORIGIN - 10_000_000

        def edge(parent, child, translation):
            return {"header": _stamp(zero, parent), "child_frame_id": child,
                    "transform": {"translation": dict(zip("xyz", translation)),
                                  "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0}}}
        edges = [edge("base_link", RGB_NAME, [0.5, 0.2, 1.0])]
        for camera in cameras:
            # The head has a valid depth-to-RGB transform but deliberately no
            # static base-to-head connection. Never invent its missing pose.
            edges.append(edge(camera + "_color_optical_frame", camera + "_depth_optical_frame", [0.0, 0.0, 0.0]))
        writer.write_message("/tf_static", tf_schema, {"transforms": edges}, log_time=zero)
        for camera in cameras:
            for stream in ("color", "depth"):
                frame = camera + "_" + stream + "_optical_frame"
                writer.write_message("/" + camera + "/" + stream + "/camera_info", info_schema, {
                    "header": _stamp(zero, frame), "height": 3, "width": 4,
                    "distortion_model": "plumb_bob", "d": [0.0] * 5,
                    "k": [2.0, 0.0, 1.5, 0.0, 2.0, 1.0, 0.0, 0.0, 1.0],
                    "r": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
                    "p": [2.0, 0.0, 1.5, 0.0, 0.0, 2.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0],
                    "binning_x": 1, "binning_y": 1,
                    "roi": {"x_offset": 0, "y_offset": 0, "height": 0, "width": 0, "do_rectify": False},
                }, log_time=zero)
        # Odom brackets every image by 10 ms so the adapter must interpolate.
        for i in range(round(duration / .02) + 2):
            seconds = i * .02 - .01
            timestamp = ORIGIN + round(seconds * 1e9)
            writer.write_message("/odom", odom_schema, {
                "header": _stamp(timestamp, "odom"), "child_frame_id": "base_link",
                "pose": {"pose": {"position": {"x": 0.0 if stationary else seconds * 2, "y": 0.0, "z": 0.0},
                                  "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0}}, "covariance": [0.0] * 36},
                "twist": {"twist": {"linear": {"x": 0.0 if stationary else 2.0, "y": 0.0, "z": 0.0},
                                    "angular": {"x": 0.0, "y": 0.0, "z": 0.0}}, "covariance": [0.0] * 36},
            }, log_time=timestamp)
        for i in range(round(duration / .2) + 1):
            timestamp = ORIGIN + i * 200_000_000
            writer.write_message("/cmd_vel", twist_schema, {
                "linear": {"x": 99.0, "y": 0.0, "z": 0.0}, "angular": {"x": 0.0, "y": 0.0, "z": -99.0}},
                log_time=timestamp)
            for number, camera in enumerate(cameras):
                rgb = io.BytesIO()
                Image.new("RGB", (4, 3), (20 * i, 20 * number, 120)).save(rgb, "JPEG")
                payload = rgb.getvalue()
                image_bytes[(camera, i)] = payload
                writer.write_message("/" + camera + "/color/image_raw/compressed", rgb_schema, {
                    "header": _stamp(timestamp, camera + "_color_optical_frame"), "format": "jpeg", "data": payload},
                    log_time=timestamp)
                values = DEPTH_MM.astype("<u2") if depth_encoding == "16UC1" else (DEPTH_MM / 1000).astype("<f4")
                depth_timestamp = timestamp + round(depth_offset_ms * 1e6)
                writer.write_message("/" + camera + "/depth/image_raw", depth_schema, {
                    "header": _stamp(depth_timestamp, camera + "_depth_optical_frame"), "height": 3, "width": 4,
                    "encoding": depth_encoding, "is_bigendian": 0, "step": values.dtype.itemsize * 4,
                    "data": values.tobytes()}, log_time=depth_timestamp)
            if wrists:
                for wrist in (1, 3):
                    rgb = io.BytesIO()
                    Image.new("RGB", (4, 3), (wrist * 60, 0, 0)).save(rgb, "JPEG")
                    writer.write_message(f"/camera{wrist}/usb_cam{wrist}/image_raw/image_compressed", rgb_schema, {
                        "header": _stamp(timestamp, "camera_frame"), "format": "jpeg", "data": rgb.getvalue()},
                        log_time=timestamp)
    return session, image_bytes


class McapToInternNavTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def convert(self, session, *, output="output", annotation=None, **changes):
        annotation_file = None
        if annotation is not None:
            annotation_file = self.root / (output + "-annotation.json")
            annotation_file.write_text(json.dumps(annotation), encoding="utf-8")
        args = Namespace(session=session, output=self.root / output, annotation_file=annotation_file,
                         start_seconds=0.0, end_seconds=None, sample_hz=5.0, max_frames=0,
                         all_images=True, parquet=True, min_duration_s=0.0, min_path_length_m=0.0,
                         sync_tolerance_ms=60.0)
        for key, value in changes.items():
            setattr(args, key, value)
        report = adapter.convert(args)
        self.assertEqual(validate_export(args.output), json.loads(json.dumps(report)))
        table = pq.read_table(args.output / "data/chunk-000/episode_000000.parquet")
        return args.output, report, table

    def test_numeric_training_schema_and_measured_odom_not_commands(self):
        session, source_images = make_session(self.root)
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in (session / "episode.json", session / "raw/bag/fixture.mcap")}
        output, report, table = self.convert(session)
        self.assertEqual(report["frame_count"], 6)
        rows = table.to_pylist()
        self.assertTrue(pa.types.is_fixed_size_list(table.schema.field("observation.state").type))
        expected_schema = upstream()._episode_schema([type("View", (), {"name": RGB_NAME})()])
        self.assertEqual(table.schema, expected_schema)
        np.testing.assert_allclose([row["observation.state"][0] for row in rows], np.arange(6) * .4, atol=1e-6)
        np.testing.assert_allclose([row["action.continuous"] for row in rows], [[2, 0]] * 6)
        for i, row in enumerate(rows):
            expected_pose = np.eye(4)
            expected_pose[:3, 3] = [i * .4 + .5, .2, 1.0]
            np.testing.assert_allclose(row["pose." + RGB_NAME], expected_pose, atol=1e-6)
            self.assertEqual(row["goal." + RGB_NAME], [-1, -1])
            self.assertIsNone(row["remaining_geodesic_dist_to_goal"])
            self.assertIsNone(row["clearance_m"])
            self.assertEqual(len(row["lidar"]), 36)
            self.assertNotEqual(row["trajectory_source"], "expert")
            rgb = output / "videos/chunk-000" / ("observation.images.rgb." + RGB_NAME) / f"episode_000000_{i}.jpg"
            self.assertEqual(rgb.read_bytes(), source_images[("camera_chassis_front", i)])
        depth = output / "videos/chunk-000" / ("observation.images.depth." + RGB_NAME) / "episode_000000_0.png"
        np.testing.assert_array_equal(np.asarray(Image.open(depth)), DEPTH_MM)
        info = json.loads((output / "meta/info.json").read_text())
        self.assertEqual(info["codebase_version"], "v2.1")
        self.assertEqual(info["navarena_extensions"]["action_source"], "odom_twist")
        self.assertEqual(report["training_capabilities"], ["continuous_control_bc"])
        self.assertIn("expert_global_plan", report["missing_fields"])
        reference = pq.read_table(output / "meta/reference_paths.parquet").to_pylist()[0]
        self.assertEqual(reference["reference_path_source"], "recorded_odom")
        self.assertEqual(reference["reference_path_planner"], "none")
        self.assertEqual(reference["reference_path_num_points"], 6)
        self.assertTrue((output / "meta/episodes_stats.jsonl").is_file())
        self.assertEqual(before, {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                 for p in (session / "episode.json", session / "raw/bag/fixture.mcap")})

    def test_object_navigation_and_manipulation_are_distinct_and_target_not_fabricated(self):
        session, _ = make_session(self.root)
        annotation = {"task_type": "ObjectNav", "instruction": "go to the trash",
                      "manipulation_instruction": "pick up the trash and put it in the bin",
                      "qc_annotation": {"category": "Trash", "category_id": 136}}
        output, _, table = self.convert(session, annotation=annotation)
        episode = json.loads((output / "meta/episode.json").read_text())
        task = json.loads((output / "meta/tasks.jsonl").read_text())
        self.assertEqual(episode["instruction"], annotation["instruction"])
        self.assertEqual(episode["manipulation_instruction"], annotation["manipulation_instruction"])
        self.assertEqual(task["task"], annotation["instruction"])
        self.assertEqual(task["manipulation_instruction"], annotation["manipulation_instruction"])
        rows = table.to_pylist()
        self.assertTrue(all(row["goal_object_category"] == "Trash" for row in rows))
        self.assertTrue(all(row["goal_position_x"] is None for row in rows))
        self.assertAlmostEqual(rows[0]["nav_goal_position_x"], 2.0)
        self.assertEqual(rows[-1]["terminal_reason"], "inferred_reviewed_segment_end")

    def test_reviewed_pixel_goal_is_written_only_to_matching_camera_frame(self):
        session, _ = make_session(self.root)
        annotation = {"task_type": "ObjectNav", "instruction": "go to the trash",
                      "qc_annotation": {"category": "Trash", "category_id": 136,
                        "pixel_goal": {"camera": "/camera_chassis_front/color/image_raw/compressed",
                                        "x": 2, "y": 1, "timestamp_s": .4,
                                        "source": "human"}}}
        output, report, table = self.convert(session, annotation=annotation)
        rows = table.to_pylist()
        annotated = [index for index, row in enumerate(rows)
                     if row["goal." + RGB_NAME] != [-1, -1]]
        self.assertEqual(annotated, [2])
        self.assertEqual(rows[2]["goal." + RGB_NAME], [2, 1])
        self.assertEqual(rows[2]["relative_goal_frame_id." + RGB_NAME], 2)
        self.assertNotIn("pixel_goal", report["missing_fields"])
        self.assertEqual(report["pixel_goal_provenance"]["status"], "applied")
        world = report["pixel_goal_provenance"]["world_coordinate"]
        self.assertEqual(report["pixel_goal_provenance"]["world_coordinate_status"], "applied")
        self.assertEqual(world["world_frame"], "odom")
        self.assertEqual(world["depth_mm"], 4000)
        np.testing.assert_allclose(world["world_xyz_m"], [2.3, 0.2, 5.0], atol=1e-6)
        episode = json.loads((output / "meta/episode.json").read_text())
        self.assertEqual(episode["object_world_coordinate"], world)
        points = [json.loads(line) for line in
                  (output / "meta/object_points.jsonl").read_text().splitlines()]
        self.assertEqual(points[0]["coordinate_frame"], "odom")
        self.assertEqual(points[0]["world_xyz_m"], world["world_xyz_m"])
        self.assertEqual(json.loads((output / "meta/info.json").read_text())[
            "navarena_extensions"]["object_points"]["path"], "meta/object_points.jsonl")
        self.assertEqual(json.loads((output / "meta/info.json").read_text())[
            "navarena_extensions"]["pixel_goal_provenance"]["frame_index"], 2)
        # The normal export validator accepts the explicit provenance and
        # still rejects fabricated points on all other frames/cameras.
        self.assertEqual(validate_export(output), json.loads(json.dumps(report)))

    def test_pixel_goal_without_timestamp_stays_unapplied(self):
        session, _ = make_session(self.root)
        annotation = {"task_type": "ObjectNav", "instruction": "go to the trash",
                      "qc_annotation": {"category": "Trash", "category_id": 136,
                        "pixel_goal": {"camera": "/camera_chassis_front/color/image_raw/compressed",
                                        "x": 2, "y": 1, "source": "ai"}}}
        output, report, table = self.convert(session, annotation=annotation)
        self.assertTrue(all(row["goal." + RGB_NAME] == [-1, -1] for row in table.to_pylist()))
        self.assertEqual(report["pixel_goal_provenance"]["status"], "not_applied")
        self.assertIn("pixel_goal", report["missing_fields"])

    def test_unknown_head_pose_remains_nested_null_but_known_chassis_is_numeric(self):
        session, _ = make_session(self.root, head=True)
        output, report, table = self.convert(session)
        for row in table.to_pylist():
            self.assertEqual(row["pose." + HEAD_NAME], [[None] * 4 for _ in range(4)])
            self.assertTrue(np.isfinite(np.asarray(row["pose." + RGB_NAME])).all())
        cameras = json.loads((output / "meta/camera_config.json").read_text())["cameras"]
        head = next(c for c in cameras if c["name"] == HEAD_NAME)
        self.assertIsNone(head["extrinsic"])
        self.assertIsNone(head["height_m"])
        self.assertFalse(head["pose_available"])
        self.assertIn("pose." + HEAD_NAME, report["missing_fields"])
        self.assertIn("camera_pose", report["unsupported_capabilities"])

    def test_float_depth_metres_become_uint16_mm_without_per_image_normalization(self):
        session, _ = make_session(self.root, depth_encoding="32FC1")
        output, _, _ = self.convert(session)
        path = output / "videos/chunk-000" / ("observation.images.depth." + RGB_NAME) / "episode_000000_0.png"
        np.testing.assert_array_equal(np.asarray(Image.open(path)), DEPTH_MM)

    def test_depth_previews_keep_metric_pixels_and_report_measured_coverage(self):
        session, _ = make_session(self.root, head=True)
        output, report, _ = self.convert(session)
        raw = output / 'videos/chunk-000' / ('observation.images.depth.' + RGB_NAME) / 'episode_000000_0.png'
        np.testing.assert_array_equal(np.asarray(Image.open(raw)), DEPTH_MM)
        preview = output / 'qc/depth_preview' / ('observation.images.depth.' + RGB_NAME) / 'episode_000000_0.png'
        with Image.open(preview) as image:
            self.assertEqual(image.mode, 'RGB')
            self.assertTrue(np.asarray(image).any())
        manifest = json.loads((output / 'qc/depth_preview/manifest.json').read_text())
        self.assertTrue(manifest['preview_only'])
        self.assertTrue(manifest['depth_data_unchanged'])
        self.assertEqual(manifest['camera_count'], 2)
        self.assertEqual(manifest['frame_count'], report['frame_count'] * 2)
        self.assertTrue((output / 'qc/depth_preview/index.html').is_file())
        item = next(camera for camera in report['depth_quality']['cameras'] if camera['name'] == RGB_NAME)
        self.assertEqual(item['source']['valid_count'], int(np.count_nonzero(DEPTH_MM)) * report['frame_count'])
        self.assertEqual(item['exported']['valid_count'], item['source']['valid_count'])
        self.assertEqual(item['exported']['empty_frame_count'], 0)
        report['depth_quality']['cameras'][0]['exported']['valid_count'] -= 1
        (output / 'qc/report.json').write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, 'depth quality statistics differ'):
            validate_export(output)

    def test_an_entirely_empty_depth_stream_is_not_published(self):
        session, _ = make_session(self.root)
        with patch.object(adapter, 'depth_array', return_value=np.zeros_like(DEPTH_MM)):
            with self.assertRaisesRegex(ValueError, 'source depth has no valid pixels'):
                self.convert(session)

    def test_registration_that_loses_every_depth_point_is_not_published(self):
        session, _ = make_session(self.root)
        with patch.object(adapter, 'register_depth_to_rgb', return_value=np.zeros_like(DEPTH_MM)):
            with self.assertRaisesRegex(ValueError, 'registration produced no valid pixels'):
                self.convert(session)

    def test_isolated_empty_depth_frames_are_reported_without_fabricating_pixels(self):
        session, _ = make_session(self.root)
        original = adapter.depth_array
        calls = 0

        def with_one_empty(item):
            nonlocal calls
            calls += 1
            return np.zeros_like(DEPTH_MM) if calls == 1 else original(item)

        with patch.object(adapter, 'depth_array', side_effect=with_one_empty):
            output, report, _ = self.convert(session)
        camera = report['depth_quality']['cameras'][0]
        self.assertEqual(camera['source']['empty_frame_count'], 1)
        self.assertEqual(camera['exported']['empty_frame_count'], 1)
        self.assertEqual(report['depth_quality']['warnings'], [{'camera': RGB_NAME, 'empty_frame_count': 1}])
        raw = output / 'videos/chunk-000' / ('observation.images.depth.' + RGB_NAME) / 'episode_000000_0.png'
        self.assertFalse(np.asarray(Image.open(raw)).any())
        self.assertEqual(validate_export(output)['depth_quality'], report['depth_quality'])

    def test_approved_log_window_preserves_warmed_static_calibration(self):
        session, _ = make_session(self.root)
        output, report, table = self.convert(session, start_seconds=.21, end_seconds=.81)
        self.assertEqual(report["frame_count"], 4)
        rows = table.to_pylist()
        np.testing.assert_allclose([row["observation.state"][0] for row in rows], [.4, .8, 1.2, 1.6], atol=1e-6)
        np.testing.assert_allclose([row["timestamp"] for row in rows], [0, .2, .4, .6], atol=1e-6)
        np.testing.assert_allclose(rows[0]["pose." + RGB_NAME][2][3], 1.0)
        episode = json.loads((output / "meta/episode.json").read_text())
        self.assertEqual(episode["source_window_s"], [.21, .81])

    def test_stationary_navigation_is_filtered_by_one_metre_default_threshold(self):
        session, _ = make_session(self.root, stationary=True, duration=6.0)
        with self.assertRaisesRegex(ValueError, "duration/path/synchronization gates"):
            self.convert(session, min_duration_s=5.0, min_path_length_m=1.0)
        self.assertFalse((self.root / "output/meta/episodes.jsonl").exists())

    def test_images_outside_sixty_ms_tolerance_are_rejected_not_carried_forward(self):
        session, _ = make_session(self.root, depth_offset_ms=80)
        with self.assertRaisesRegex(ValueError, "fewer than two synchronized frames"):
            self.convert(session)
        self.assertFalse((self.root / "output/meta/episodes.jsonl").exists())

    def test_duplicate_wrist_frame_ids_do_not_overwrite_each_other(self):
        session, _ = make_session(self.root, wrists=True)
        output, _, table = self.convert(session)
        cameras = json.loads((output / "meta/camera_config.json").read_text())["cameras"]
        wrists = [c for c in cameras if c["rgb_topic"].startswith(("/camera1/", "/camera3/"))]
        self.assertEqual(len(wrists), 2)
        self.assertNotEqual(wrists[0]["name"], wrists[1]["name"])
        files = [output / "videos/chunk-000" / ("observation.images.rgb." + c["name"]) / "episode_000000_0.jpg" for c in wrists]
        self.assertNotEqual(files[0].read_bytes(), files[1].read_bytes())
        for camera in wrists:
            self.assertEqual(table.to_pylist()[0]["pose." + camera["name"]], [[None]*4 for _ in range(4)])


if __name__ == "__main__":
    unittest.main()
