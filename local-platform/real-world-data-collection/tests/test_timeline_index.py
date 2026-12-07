"""Synthetic MCAPs exercise exact bag-time seeks without any robot or network."""
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from types import SimpleNamespace as Obj

from mcap.writer import Writer, CompressionType, IndexType
from mcap_ros2._dynamic import serialize_dynamic
from PIL import Image

from timeline_index import (Timeline, build_index, session_paths, cache_path,
                            ByteLRU, json_payload, image_preview, confined)

HEADER = """\n================================================================================
MSG: std_msgs/Header
builtin_interfaces/Time stamp
string frame_id
================================================================================
MSG: builtin_interfaces/Time
int32 sec
uint32 nanosec
"""
POSE = """std_msgs/Header header
geometry_msgs/Pose pose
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
MSG: geometry_msgs/Quaternion
float64 x
float64 y
float64 z
float64 w
""" + HEADER
COMPRESSED = "std_msgs/Header header\nstring format\nuint8[] data\n" + HEADER
JOINT = "std_msgs/Header header\nstring[] name\nfloat64[] position\nfloat64[] velocity\nfloat64[] effort\n" + HEADER
ORIGIN = 1790046464011208860


def make_fixture(root, compression=CompressionType.ZSTD, indexes=IndexType.ALL, chunking=True):
    session = root / "raw/robot/2026-09-22/test_run"
    bag = session / "raw/bag"
    bag.mkdir(parents=True)
    (session / "episode.json").write_text(json.dumps({"recording_status": "completed", "robot_id": "robot"}))
    path = bag / "bag_0.mcap"
    with path.open("wb") as f:
        writer = Writer(f, chunk_size=400, compression=compression, index_types=indexes, use_chunking=chunking)
        writer.start(profile="ros2")
        def register(topic, typ, definition, encoding="ros2msg"):
            sid = writer.register_schema(typ, encoding, definition.encode())
            cid = writer.register_channel(topic, "cdr", sid)
            encode = serialize_dynamic(typ, definition)[typ] if encoding == "ros2msg" else lambda x: b"opaque"
            return lambda t, payload: writer.add_message(cid, ORIGIN+int(t*1e9), encode(payload), ORIGIN+int(t*1e9))
        pose = register("/odom", "geometry_msgs/msg/PoseStamped", POSE)
        joints = register("/joint_states", "sensor_msgs/msg/JointState", JOINT)
        image = register("/head/image/compressed", "sensor_msgs/msg/CompressedImage", COMPRESSED)
        unknown = register("/custom", "custom/msg/Unknown", "opaque", "ros2idl")
        def header(frame):
            return {"stamp": {"sec": 3, "nanosec": 5}, "frame_id": frame}
        # Deliberately out-of-order recording: SQLite uses bag log time, not
        # file order, image header time, or a separate camera time-zero.
        for t, frame in [(2, "map"), (0, "map"), (3, "odom")]:
            pose(t, {"header": header(frame), "pose": {"position": {"x": t, "y": t*2, "z": 0.0},
                       "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0}}})
        joints(1, {"header": header("base"), "name": ["left_gripper"], "position": [0.3], "velocity": [], "effort": []})
        buf = io.BytesIO()
        Image.new("RGB", (8, 6), (255, 0, 0)).save(buf, "JPEG")
        image(1.5, {"header": header("camera"), "format": "jpeg", "data": buf.getvalue()})
        unknown(2.5, {})
        writer.finish()
    return session


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.cache = self.root / ".timeline-cache"
        self.session = make_fixture(self.root)
        self.idx = build_index(self.session, self.cache, lambda _: None)
        self.engine = Timeline(self.session, self.idx)
        self.topics = {x["topic"]: x["id"] for x in self.engine.info()["topics"]}

    def tearDown(self):
        self.temp.cleanup()

    def sample(self, topic, t):
        return self.engine.snapshot(t, [self.topics[topic]])["samples"][0]

    def test_shared_time_origin_and_no_future_message(self):
        self.assertEqual(self.engine.info()["time_zero_ns"], str(ORIGIN))
        self.assertEqual(self.engine.duration, 3)
        self.assertEqual(self.sample("/joint_states", .5)["status"], "empty")
        row = self.sample("/odom", 1.75)
        self.assertEqual(row["t"], 0)
        self.assertEqual(row["age_s"], 1.75)
        self.assertEqual(row["header_timestamp_ns"], "3000000005")
        self.assertEqual(row["bag_timestamp_ns"], str(ORIGIN))

    def test_image_and_exact_step(self):
        self.assertEqual(self.sample("/head/image/compressed", 1.49)["status"], "empty")
        row = self.sample("/head/image/compressed", 1.5)
        self.assertEqual(row["status"], "ok", row)
        self.assertEqual(row["payload"]["width"], 8)
        self.assertEqual(self.engine.image(row["sample_id"])[:2], b"\xff\xd8")
        self.assertEqual(self.engine.step(self.topics["/odom"], 0, "next")["t"], 2)
        self.assertEqual(self.engine.step(self.topics["/odom"], 0, "prev")["t"], None)

    def test_unknown_schema_not_fake_data(self):
        row = self.sample("/custom", 3)
        self.assertEqual(row["status"], "unsupported")
        self.assertIsNone(row["payload"])
        self.assertEqual(row["age_s"], .5)

    def test_frame_groups_remain_separate(self):
        result = self.engine.trajectory(self.topics["/odom"], 4)
        groups = {r["frame_id"]: r["points"] for r in result["groups"]}
        self.assertEqual(set(groups), {"map", "odom"})
        self.assertEqual(groups["odom"][0]["x"], 3)
        self.assertEqual(result["decode_errors"], 0)

    def test_query_bounds_and_path_escape(self):
        for t in [float("nan"), -1, 4, float("inf")]:
            with self.assertRaises(ValueError):
                self.engine.snapshot(t, [self.topics["/odom"]])
        with self.assertRaises(ValueError):
            self.engine.snapshot(1, [])
        with self.assertRaises(KeyError):
            self.engine.snapshot(1, ["../escape"])
        with self.assertRaises(ValueError):
            self.engine.trajectory(self.topics["/odom"], 4001)
        with self.assertRaises(ValueError):
            confined(self.root / "../escape", self.root)

    def test_index_contains_offsets_not_payloads(self):
        with closing(sqlite3.connect(self.idx)) as db:
            self.assertEqual(db.execute("select count(*) from messages").fetchone()[0], 6)
            plan = db.execute("EXPLAIN QUERY PLAN SELECT * FROM messages WHERE topic_id=? AND t_ns<=? ORDER BY t_ns DESC,id DESC LIMIT 1", (self.topics["/odom"], ORIGIN)).fetchall()
            self.assertTrue(any("messages_topic_time" in str(r) for r in plan))
        self.assertEqual(session_paths(self.root), {"test_run": self.session})

    def test_source_change_rejected(self):
        p = self.session / "raw/bag/bag_0.mcap"
        original = p.read_bytes()
        p.write_bytes(original + b"x")
        with self.assertRaises(ValueError):
            Timeline(self.session, self.idx)
        self.assertEqual(self.sample("/odom", 1)["status"], "decode_error")

    def test_cache_bounded(self):
        cache = ByteLRU(10)
        cache.put("a", b"12345")
        cache.put("b", b"123456")
        self.assertIsNone(cache.get("a"))
        self.assertLessEqual(cache.size, 10)
        cache.put("big", b"1"*30)
        self.assertLessEqual(cache.size, 10)

    def test_large_payload_truncation(self):
        value = json_payload({"data": list(range(100000))})
        self.assertTrue(value["data"]["_truncated"])
        self.assertEqual(value["data"]["total_length"], 100000)
        self.assertEqual(len(value["data"]["values"]), 256)

    def test_depth_padding_and_endianness(self):
        msg = Obj(height=1, width=2, step=6, encoding="16UC1", is_bigendian=1,
                  data=struct.pack(">HHH", 1000, 2000, 9999))
        data, meta = image_preview(msg, "depth")
        self.assertEqual(meta["max_native"], 2000)
        self.assertEqual(meta["min_native"], 1000)
        self.assertIn("not inferred", meta["unit"])
        self.assertTrue(data)


class FormatTests(unittest.TestCase):
    def test_chunk_formats_and_no_message_index(self):
        for compression, indexes, chunking in [
            (CompressionType.NONE, IndexType.ALL, True),
            (CompressionType.LZ4, IndexType.ALL, True),
            (CompressionType.ZSTD, IndexType.CHUNK, True),
            (CompressionType.NONE, IndexType.ALL, False),
        ]:
            with self.subTest(compression=compression, indexes=indexes, chunking=chunking), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                session = make_fixture(root, compression, indexes, chunking)
                index = build_index(session, root / ".cache", lambda _: None)
                engine = Timeline(session, index)
                tid = next(x["id"] for x in engine.info()["topics"] if x["topic"] == "/odom")
                self.assertEqual(engine.snapshot(2, [tid])["samples"][0]["payload"]["pose"]["position"]["x"], 2)


if __name__ == "__main__":
    unittest.main()
