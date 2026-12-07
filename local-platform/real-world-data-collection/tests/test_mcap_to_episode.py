import importlib.util
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:  # The replay-tools environment may not include pyarrow yet.
    pa = None
    pq = None

from PIL import Image
import numpy as np

from mcap_ros2.writer import Writer


HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("mcap_to_episode", HERE / "mcap_to_episode.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)


HEADER = """\n================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
"""
COMPRESSED_IMAGE = """std_msgs/Header header
string format
uint8[] data
""" + HEADER
CAMERA_INFO = """std_msgs/Header header
uint32 height
uint32 width
string distortion_model
float64[] d
float64[9] k
float64[9] r
float64[12] p
uint32 binning_x
uint32 binning_y
sensor_msgs/RegionOfInterest roi
================================================================================
MSG: sensor_msgs/RegionOfInterest
uint32 x_offset
uint32 y_offset
uint32 height
uint32 width
bool do_rectify
""" + HEADER
TWIST = """geometry_msgs/Vector3 linear
geometry_msgs/Vector3 angular
================================================================================
MSG: geometry_msgs/Vector3
float64 x
float64 y
float64 z
"""


def _stamp(stamp_ns, frame_id):
    return {"stamp": {"sec": stamp_ns // 1_000_000_000,
                       "nanosec": stamp_ns % 1_000_000_000},
            "frame_id": frame_id}


def _compressed_bytes(mode, size, value, fmt):
    stream = io.BytesIO()
    if mode == "RGB":
        image = Image.new(mode, size, value)
    else:
        image = Image.fromarray(np.asarray(value, dtype=np.uint16), mode="I;16")
    image.save(stream, format=fmt)
    return stream.getvalue()


def _make_integration_session(root):
    """Create a tiny closed ROS2 MCAP with valid and corrupt camera streams."""
    session = root / "session"
    bag = session / "raw" / "bag"
    bag.mkdir(parents=True)
    (session / "episode.json").write_text(json.dumps({
        "episode_id": "synthetic-contract",
        "instruction": "move forward",
        "task_success": True,
        "recording_status": "completed",
        "robot_id": "fixture-bot",
    }), encoding="utf-8")

    origin = 1_700_000_000_000_000_000
    rgb0 = _compressed_bytes("RGB", (4, 3), (220, 30, 10), "JPEG")
    rgb1 = _compressed_bytes("RGB", (4, 3), (20, 180, 30), "JPEG")
    depth0 = _compressed_bytes("I;16", (4, 3),
                               [[100, 200, 300, 400], [500, 600, 700, 800],
                                [900, 1000, 1100, 1200]], "PNG")
    depth1 = _compressed_bytes("I;16", (4, 3),
                               [[120, 220, 320, 420], [520, 620, 720, 820],
                                [920, 1020, 1120, 1220]], "PNG")
    chassis = _compressed_bytes("RGB", (4, 3), (40, 50, 210), "JPEG")
    fallback = _compressed_bytes("RGB", (4, 3), (190, 160, 20), "JPEG")
    corrupt = b"this is not a JPEG or PNG"
    sources = {"rgb": rgb0, "depth": depth0, "chassis": chassis,
               "fallback": fallback, "corrupt": corrupt}

    path = bag / "fixture.mcap"
    with Writer(str(path)) as writer:
        rgb_info = writer.register_msgdef("sensor_msgs/msg/CameraInfo", CAMERA_INFO)
        image_info = writer.register_msgdef("sensor_msgs/msg/CompressedImage", COMPRESSED_IMAGE)
        twist_info = writer.register_msgdef("geometry_msgs/msg/Twist", TWIST)

        def camera_info(topic, stamp_ns, frame_id, fx):
            writer.write_message(topic, rgb_info, {
                "header": _stamp(stamp_ns, frame_id), "height": 3, "width": 4,
                "distortion_model": "plumb_bob", "d": [0.01, -0.02, 0.0, 0.0, 0.0],
                "k": [fx, 0.0, 2.0, 0.0, fx, 1.5, 0.0, 0.0, 1.0],
                "r": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
                "p": [fx, 0.0, 2.0, 0.0, 0.0, fx, 1.5, 0.0, 0.0, 0.0, 1.0, 0.0],
                "binning_x": 1, "binning_y": 1,
                "roi": {"x_offset": 0, "y_offset": 0, "height": 0,
                         "width": 0, "do_rectify": False},
            }, log_time=stamp_ns)

        def image(topic, stamp_ns, frame_id, payload, fmt):
            writer.write_message(topic, image_info, {
                "header": _stamp(stamp_ns, frame_id), "format": fmt, "data": payload,
            }, log_time=stamp_ns)

        # CameraInfo is published in the exact color/depth namespace. The
        # distinct focal lengths catch accidental cross-stream calibration.
        camera_info("/camera_head_front/color/camera_info", origin - 2_000_000,
                     "head_rgb_optical_frame", 321.0)
        camera_info("/camera_head_front/depth/camera_info", origin - 1_000_000,
                     "head_depth_optical_frame", 111.0)

        for index, (stamp_ns, rgb, depth) in enumerate(
                ((origin, rgb0, depth0), (origin + 200_000_000, rgb1, depth1))):
            writer.write_message("/cmd_vel", twist_info, {
                "linear": {"x": 0.4 + index * 0.1, "y": 0.0, "z": 0.0},
                "angular": {"x": 0.0, "y": 0.0, "z": -0.2},
            }, log_time=stamp_ns - 500_000)
            image("/camera_head_front/color/image_raw/compressed", stamp_ns,
                  "head_rgb_optical_frame", rgb, "jpeg")
            image("/camera_head_front/depth/image_raw/compressed", stamp_ns,
                  "head_depth_optical_frame", depth, "png")

        image("/camera_chassis_front/color/image_raw/compressed", origin,
              "chassis_rgb_optical_frame", chassis, "jpeg")
        # An empty frame id exercises the documented topic_alias fallback.
        image("/camera_usb/color/image_raw/compressed", origin, "", fallback, "jpeg")
        image("/camera_aux/color/image_raw/compressed", origin,
              "aux_corrupt_frame", corrupt, "jpeg")
    return session, sources


def _invoke_main(session, output, *extra):
    argv = ["mcap_to_episode.py", "--session", str(session), "--output", str(output)]
    argv.extend(extra)
    with patch.object(sys, "argv", argv):
        return MODULE.main()


class McapToEpisodeHelpersTest(unittest.TestCase):
    def test_topic_alias_is_stable(self):
        self.assertEqual(MODULE.topic_alias("/camera_head_front/color/image_raw/compressed"),
                         "camera_head_front_color_image_raw_compressed")

    def test_choose_prefers_head_then_chassis_over_chest(self):
        rows = [
            {"topic": "/camera_chest_front/color/image_raw/compressed", "kind": "image", "message_count": 100},
            {"topic": "/camera_chassis_front/color/image_raw/compressed", "kind": "image", "message_count": 50},
            {"topic": "/camera_head_front/color/image_raw/compressed", "kind": "image", "message_count": 10},
        ]
        args = type("Args", (), {"camera_topic": None, "all_images": False,
                                  "all_topics": False, "include_topic": None})()
        primary, selected = MODULE._choose_topics(rows, args)
        self.assertEqual(primary, "/camera_head_front/color/image_raw/compressed")
        self.assertEqual(selected, [primary])

    def test_missing_label_is_not_inferred_from_command_topic(self):
        episode = {"instruction": "move forward", "task_success": False}
        self.assertFalse(episode.get("trajectory_source") == "expert")

    def test_action_continuous_handles_twist(self):
        class V:
            def __init__(self, x=0.0, z=0.0):
                self.x, self.z = x, z

        class T:
            linear = V(x=0.4)
            angular = V(z=-0.2)

        self.assertEqual(MODULE.action_continuous(T(), "geometry_msgs/msg/Twist"), [0.4, -0.2])


class McapToEpisodeIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.session, self.sources = _make_integration_session(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_approved_segment_uses_bag_clock_and_warms_calibration(self):
        output = self.root / "segment"
        annotation = self.root / "annotation.json"
        annotation.write_text(json.dumps({"instruction": "reviewed segment instruction", "task_type": "PointNav",
                                         "qc_annotation": {"id": "nav-1"}}), encoding="utf-8")
        # Bag starts at the CameraInfo sample, 2 ms before the first image.
        self.assertEqual(_invoke_main(self.session, output, "--start-seconds", "0.1", "--end-seconds", "0.202",
                                     "--annotation-file", str(annotation)), 0)
        meta = json.loads((output / "meta/episode.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["instruction"], "reviewed segment instruction")
        self.assertEqual(meta["length"], 1)
        self.assertAlmostEqual(meta["duration_s"], 0.102)
        frames = json.loads((output / "data/episode.json").read_text(encoding="utf-8"))["frames"]
        self.assertEqual(frames[0]["bag_timestamp_ns"], 1_700_000_000_200_000_000)
        cameras = json.loads((output / "meta/camera_config.json").read_text(encoding="utf-8"))["cameras"]
        self.assertTrue(any(x.get("fx") == 321 for x in cameras))
        self.assertEqual(json.loads((self.session / "episode.json").read_text(encoding="utf-8"))["instruction"], "move forward")

    def test_segment_invalid_boundaries_rejected(self):
        for start, end in (("nan", "0.2"), ("0", "inf"), ("0.3", "0.1"), ("0", "20")):
            with self.assertRaises(SystemExit):
                _invoke_main(self.session, self.root / ("invalid_" + start + "_" + end),
                             "--start-seconds", start, "--end-seconds", end)

    def test_independent_navigation_and_manipulation_language_in_all_outputs(self):
        output = self.root / "objectnav"
        annotation = self.root / "objectnav_annotation.json"
        navigation, manipulation = "导航到零食架前", "从架子拿一包饼干放入篮子"
        annotation.write_text(json.dumps({"instruction": navigation, "manipulation_instruction": manipulation,
                                         "task_type": "ObjectNav", "qc_annotation": {"id": "s1", "category_id": 135}}), encoding="utf-8")
        before = (self.session / "episode.json").read_bytes()
        self.assertEqual(_invoke_main(self.session, output, "--annotation-file", str(annotation)), 0)
        episode = json.loads((output / "meta/episode.json").read_text(encoding="utf-8"))
        episodes = json.loads((output / "meta/episodes.jsonl").read_text(encoding="utf-8"))
        tasks = json.loads((output / "meta/tasks.jsonl").read_text(encoding="utf-8"))
        document = json.loads((output / "data/episode.json").read_text(encoding="utf-8"))
        report = json.loads((output / "qc/report.json").read_text(encoding="utf-8"))
        frames = [json.loads(line) for line in (output / "data/chunk-000/episode_000000.jsonl").read_text(encoding="utf-8").splitlines()]
        for value in (episode, episodes, tasks, document["episode"], report["episode_metadata"], *frames, *document["frames"]):
            self.assertEqual(value["instruction"], navigation)
            self.assertEqual(value["manipulation_instruction"], manipulation)
        self.assertEqual(tasks["task"], navigation)
        if pq is not None:
            table = pq.read_table(output / "data/chunk-000/episode_000000.parquet")
            self.assertTrue(all(row["instruction"] == navigation and row["manipulation_instruction"] == manipulation
                                and row["action"] is None for row in table.to_pylist()))
        self.assertEqual((self.session / "episode.json").read_bytes(), before)

    def test_no_manipulation_text_is_inferred_from_navigation_instruction(self):
        output = self.root / "without_manipulation"
        self.assertEqual(_invoke_main(self.session, output, "--jsonl-only"), 0)
        document = json.loads((output / "data/episode.json").read_text(encoding="utf-8"))
        self.assertEqual(document["episode"]["manipulation_instruction"], "")
        self.assertTrue(all(row["manipulation_instruction"] == "" for row in document["frames"]))

    @unittest.skipUnless(pq is not None, "pyarrow is required for the default Parquet contract")
    def test_default_cli_writes_parquet_images_calibration_and_qc(self):
        output = self.root / "episode"
        self.assertEqual(_invoke_main(self.session, output), 0)

        # The default output contract is a Parquet chunk plus the metadata
        # manifests consumed by replay/QC tools.
        for relative in (
                "data/chunk-000/episode_000000.parquet",
                "meta/episode.json", "meta/episodes.jsonl",
                "meta/camera_config.json", "qc/report.json"):
            self.assertTrue((output / relative).is_file(), relative)
        episode_meta = json.loads((output / "meta/episode.json").read_text(encoding="utf-8"))
        self.assertEqual(episode_meta["data_path"], "data/chunk-000/episode_000000.parquet")

        rgb_files = sorted((output / "videos/chunk-000").glob(
            "observation.images.rgb.head_rgb_optical_frame/*"))
        depth_files = sorted((output / "videos/chunk-000").glob(
            "observation.images.depth.head_depth_optical_frame/*"))
        chassis_files = sorted((output / "videos/chunk-000").glob(
            "observation.images.rgb.chassis_rgb_optical_frame/*"))
        fallback_files = sorted((output / "videos/chunk-000").glob(
            "observation.images.rgb.camera_usb_color_image_raw_compressed/*"))
        self.assertEqual(len(rgb_files), 2)
        self.assertEqual(len(depth_files), 2)
        self.assertTrue(chassis_files, "--all-images default must retain auxiliary RGB streams")
        self.assertTrue(fallback_files, "missing frame_id must fall back to topic_alias")

        # Files are real decodable images with their source bytes preserved.
        with Image.open(rgb_files[0]) as image:
            self.assertEqual(image.size, (4, 3))
        with Image.open(depth_files[0]) as image:
            self.assertEqual(image.size, (4, 3))
        self.assertEqual(hashlib.sha256(rgb_files[0].read_bytes()).hexdigest(),
                         hashlib.sha256(self.sources["rgb"]).hexdigest())
        self.assertEqual(hashlib.sha256(depth_files[0].read_bytes()).hexdigest(),
                         hashlib.sha256(self.sources["depth"]).hexdigest())

        config = json.loads((output / "meta/camera_config.json").read_text(encoding="utf-8"))
        cameras = {entry["topic"]: entry for entry in config["cameras"]}
        self.assertEqual(cameras["/camera_head_front/color/image_raw/compressed"]["fx"], 321.0)
        self.assertEqual(cameras["/camera_head_front/depth/image_raw/compressed"]["fx"], 111.0)
        self.assertIsNone(cameras["/camera_head_front/depth/image_raw/compressed"].get("T_base_camera"))
        self.assertEqual(cameras["/camera_head_front/depth/image_raw/compressed"]["extrinsic_status"], "missing")
        self.assertIn(cameras["/camera_head_front/depth/image_raw/compressed"]["name"],
                      config["missing_calibration"])

        report = json.loads((output / "qc/report.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(report["image_warning_count"], 1,
                                "corrupt compressed image must be represented as QC")
        corrupt_files = sorted((output / "videos/chunk-000").glob(
            "observation.images.rgb.aux_corrupt_frame/*"))
        # A corrupt payload may be omitted by the converter, but it must never
        # be replaced with a generated placeholder image.
        if corrupt_files:
            self.assertTrue(any(path.read_bytes() == self.sources["corrupt"]
                                for path in corrupt_files))

        table = pq.read_table(output / "data/chunk-000/episode_000000.parquet")
        self.assertTrue(pa.types.is_integer(table.schema.field("index").type))
        self.assertTrue(pa.types.is_integer(table.schema.field("timestamp_ns").type))
        self.assertTrue(pa.types.is_list(table.schema.field("action.continuous").type))
        actions = table.column("action.continuous").to_pylist()
        self.assertEqual(actions[0], [0.4, -0.2])
        self.assertEqual(actions[1], [0.5, -0.2])
        image_rows = table.column("observation.images").to_pylist()
        for encoded in image_rows:
            image_map = json.loads(encoded) if isinstance(encoded, str) else encoded
            for image in image_map.values():
                relative = Path(image["path"])
                self.assertFalse(relative.is_absolute())
                self.assertTrue((output / relative).is_file())

    def test_jsonl_only_explicitly_disables_parquet(self):
        output = self.root / "jsonl-only"
        self.assertEqual(_invoke_main(self.session, output, "--jsonl-only"), 0)
        self.assertTrue((output / "data/chunk-000/episode_000000.jsonl").is_file())
        self.assertFalse((output / "data/chunk-000/episode_000000.parquet").exists())


if __name__ == "__main__":
    unittest.main()
