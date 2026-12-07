#!/usr/bin/env python3
"""Offline, bounded-memory ROS2 bag derivation; never publishes ROS messages.

Run in the robot's sourced ROS container after rosbag has stopped:
    python derive_multimodal.py --session /recordings/session_id

Only session/derived is written. A complete multimodal.json is committed last.
Images are decoded one at a time in two passes; no frame collection is retained.
JSONL streams preserve every successfully decoded message, without downsampling.
Depth truth, TF, camera calibration and unrecognized types remain in the source
bag. Optional depth keyframes are lossless 16UC1 PNG, never colorized previews.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

from video_timing import infer_video_timing


SCHEMA_VERSION = "vln-multimodal-0.1"
DERIVER_VERSION = "2"
IMAGE_TYPES = {"sensor_msgs/msg/Image", "sensor_msgs/msg/CompressedImage"}
JSON_ROLES = {"trajectory", "joints", "commands", "poses", "tf", "camera_info"}
EXPECTED_ROLES = (
    "head_rgb", "chassis_rgb", "chest_rgb", "left_wrist_rgb", "right_wrist_rgb",
    "depth", "trajectory", "joints", "commands", "poses", "tf", "camera_info",
)


@dataclass(frozen=True)
class Options:
    fallback_fps: float = 15.0
    depth_keyframe_interval_s: float = 0.0
    depth_max_frames: int = 60
    opencv_threads: int = 1

    def validate(self):
        if not math.isfinite(self.fallback_fps) or self.fallback_fps <= 0:
            raise ValueError("fallback_fps must be finite and positive")
        if not math.isfinite(self.depth_keyframe_interval_s) or self.depth_keyframe_interval_s < 0:
            raise ValueError("depth_keyframe_interval_s must be finite and nonnegative")
        if self.depth_max_frames < 1 or self.opencv_threads < 1:
            raise ValueError("depth_max_frames and opencv_threads must be positive")


@dataclass(frozen=True)
class BagSpec:
    path: Path
    storage_id: str


def bag_spec(session: Path) -> BagSpec:
    """Honor ROS metadata instead of assuming the rosbag storage plugin."""
    bag = session / "raw" / "bag"
    metadata = bag / "metadata.yaml"
    if not bag.is_dir() or not metadata.is_file():
        raise ValueError("expected a stopped bag at session/raw/bag with metadata.yaml")
    # storage_identifier is a simple YAML scalar in rosbag2 metadata. Reading
    # that field directly avoids introducing a PyYAML dependency on the robot.
    text = metadata.read_text(encoding="utf-8-sig")
    matches = re.findall(r"^\s*storage_identifier\s*:\s*([^\r\n]+)", text, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("metadata.yaml must contain one storage_identifier")
    storage_id = matches[0].split(" #", 1)[0].strip().strip("\"'")
    if storage_id not in {"mcap", "sqlite3"}:
        raise ValueError(f"unsupported storage_identifier in metadata.yaml: {storage_id!r}")
    suffix = ".mcap" if storage_id == "mcap" else ".db3"
    if not any(bag.rglob("*" + suffix)):
        raise ValueError(f"metadata declares {storage_id}, but no {suffix} file exists")
    if any(p.stat().st_size for p in bag.rglob("*.db3-wal")):
        raise ValueError("SQLite WAL is not empty; stop/checkpoint the recorder before derivation")
    return BagSpec(bag, storage_id)


def input_identity(spec: BagSpec) -> dict:
    """Record the closed bag's file identity, including exact metadata content."""
    files = []
    for path in sorted(spec.path.rglob("*")):
        if not path.is_file():
            continue
        stat = path.stat()
        row = {"path": path.relative_to(spec.path).as_posix(),
               "size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        if path.name == "metadata.yaml":
            row["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        files.append(row)
    return {"storage_id": spec.storage_id, "files": files,
            "identity_method": "relative_path_size_mtime_ns_and_metadata_sha256"}


def stamp_ns(msg) -> int | None:
    try:
        return int(msg.header.stamp.sec) * 1_000_000_000 + int(msg.header.stamp.nanosec)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def camera_label(topic: str) -> str:
    name = topic.lower()
    for label, tokens in (
        ("left_wrist", ("left", "wrist")), ("right_wrist", ("right", "wrist")),
        ("left_wrist", ("left", "hand")), ("right_wrist", ("right", "hand")),
        ("head", ("head",)), ("chassis", ("chassis",)), ("chest", ("chest",)),
    ):
        if all(token in name for token in tokens):
            return label
    # Numbered USB cameras have no reliable left/right identity without extrinsics.
    return re.sub(r"[^a-zA-Z0-9]+", "_", topic.strip("/")).strip("_")[:72] or "camera"


def is_command_topic(topic: str) -> bool:
    """Topic semantics override reused message types such as JointState/PoseStamped.

    In particular the x2robot action arm topics contain target joint values;
    sensor_msgs/JointState alone does not establish that a stream is feedback.
    Match complete topic components so action feedback/results stay separate.
    """
    name = "/" + topic.strip("/").lower()
    return (name in {"/x2robot/action/arm1", "/x2robot/action/arm2"} or
            name.rsplit("/", 1)[-1] in {
                "commands", "command", "cmd", "cmd_vel", "pose_cmd", "joint_cmd",
                "joint_command", "joint_trajectory", "action_chunk",
            })


def topic_role(topic: str, typ: str, msg=None) -> str:
    if is_command_topic(topic):
        return "commands"
    if typ in IMAGE_TYPES:
        encoding = str(getattr(msg, "encoding", "")).upper()
        image_format = str(getattr(msg, "format", "")).lower()
        if "depth" in topic.lower() or "compresseddepth" in image_format or encoding in {"16UC1", "32FC1"}:
            return "depth"
        return camera_label(topic) + "_rgb"
    if typ == "nav_msgs/msg/Odometry" or (typ == "geometry_msgs/msg/PoseStamped" and "tracked_pose" in topic):
        return "trajectory"
    if typ == "sensor_msgs/msg/JointState":
        return "joints"
    if typ in {"std_msgs/msg/Float64MultiArray", "trajectory_msgs/msg/JointTrajectory", "geometry_msgs/msg/Twist", "geometry_msgs/msg/TwistStamped"}:
        return "commands"
    if typ == "geometry_msgs/msg/PoseStamped":
        return "poses"
    if typ == "tf2_msgs/msg/TFMessage":
        return "tf"
    if typ == "sensor_msgs/msg/CameraInfo":
        return "camera_info"
    return "raw_only"


def expected_role(topic: str, role: str) -> str:
    """Keep known purpose but unknown custom message schemas visibly unknown."""
    if role != "raw_only":
        return role
    lower = topic.lower()
    if is_command_topic(topic):
        return "commands"
    if "end_pose" in lower or "eef_pose" in lower:
        return "poses"
    if "joint_states" in lower:
        return "joints"
    if "commands" in lower or "joint_trajectory" in lower:
        return "commands"
    return role


def json_value(value):
    """ROS message -> JSON primitives, retaining complete arrays and fields."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        # RFC-compliant JSON; NaN/Inf are explicit strings rather than lost values.
        return value if math.isfinite(value) else str(value)
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    if hasattr(value, "get_fields_and_field_types"):
        return {key: json_value(getattr(value, key)) for key in value.get_fields_and_field_types()}
    if hasattr(value, "tolist"):
        return json_value(value.tolist())
    if isinstance(value, (list, tuple, bytes, bytearray)) or hasattr(value, "__iter__"):
        return [json_value(item) for item in value]
    if hasattr(value, "__dict__"):
        return {key: json_value(item) for key, item in vars(value).items() if not key.startswith("_")}
    raise TypeError(f"cannot convert {type(value).__name__} to JSON")


def message_row(topic: str, msg, bag_time_ns: int, time_origin_ns: int) -> dict:
    """All playback rows share the bag clock; the sensor clock remains available."""
    return {"t": (bag_time_ns - time_origin_ns) / 1_000_000_000,
            "time_ns": bag_time_ns, "header_timestamp_ns": stamp_ns(msg),
            "bag_timestamp_ns": bag_time_ns, "topic": topic,
            "frame_id": str(getattr(getattr(msg, "header", None), "frame_id", "")),
            "timestamp_source": "bag_timestamp_ns"}


def pose_fields(pose) -> dict:
    return {"x": pose.position.x, "y": pose.position.y, "z": pose.position.z,
            "qx": pose.orientation.x, "qy": pose.orientation.y,
            "qz": pose.orientation.z, "qw": pose.orientation.w}


def data_row(topic, typ, role, msg, bag_time_ns, origin):
    row = message_row(topic, msg, bag_time_ns, origin)
    if role == "trajectory":
        if typ == "nav_msgs/msg/Odometry":
            row.update(pose_fields(msg.pose.pose))
            row.update(vx=msg.twist.twist.linear.x, vy=msg.twist.twist.linear.y,
                       wz=msg.twist.twist.angular.z, child_frame_id=msg.child_frame_id)
        else:
            row.update(pose_fields(msg.pose))
            row.update(vx=None, vy=None, wz=None)
        row["measurement_kind"] = "measured"
    elif role == "joints":
        row.update(name=list(msg.name), position=list(msg.position),
                   velocity=list(msg.velocity), effort=list(msg.effort),
                   measurement_kind="measured")
    elif role == "poses":
        row.update(pose_fields(msg.pose))
        row["measurement_kind"] = "reported_pose"
    else:
        row["data"] = json_value(msg)
        if role == "commands":
            row["measurement_kind"] = "command"
            row["type"] = typ
    return json_value(row)


class FrameClock:
    """Constant-memory equivalent of infer_video_timing over complete frame rows.

    Validate *every* timestamp while streaming, then use the shared timing helper
    on endpoints and multiply its one-interval rate by the actual interval count.
    An invalid middle timestamp invalidates the entire clock, as in the helper.
    """
    def __init__(self):
        self.count = 0
        self.first = {}
        self.last = {}
        self.invalid = {}

    def add(self, header_ns, bag_ns):
        row = {"timestamp_ns": header_ns, "bag_timestamp_ns": bag_ns}
        for key, value in row.items():
            if key not in self.invalid:
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    self.invalid[key] = f"{key} invalid at frame {self.count}"
                elif self.count and value <= self.last[key]:
                    self.invalid[key] = f"{key} not strictly increasing at frame {self.count}"
        if not self.count:
            self.first = row.copy()
        self.last = row
        self.count += 1

    def timing(self, fallback_fps):
        if self.count < 2:
            return infer_video_timing([self.first] if self.count else [], fallback_fps)
        first, last = self.first.copy(), self.last.copy()
        for key in self.invalid:
            first[key] = None
        timing = infer_video_timing([first, last], fallback_fps)
        timing["frame_count"] = self.count
        if timing["timing_source"] != "fallback":
            field = timing["timing_source"]
            timing["fps"] = (self.count - 1) * 1_000_000_000 / (self.last[field] - self.first[field])
        timing["duration_s"] = self.count / timing["fps"]
        timing["warnings"].extend(self.invalid.values())
        return timing


class RosRuntime:
    """Lazy ROS/OpenCV adapter; pure helpers and fake tests need neither library."""
    def __init__(self, opencv_threads=1):
        import rosbag2_py
        from rclpy.serialization import deserialize_message
        from rosidl_runtime_py.utilities import get_message
        self.rosbag = rosbag2_py
        self.deserialize_message = deserialize_message
        self.get_message = get_message
        self.types = {}
        self.type_errors = {}
        self.opencv_threads = opencv_threads
        self.cv = None
        self.np = None
        self.bridge = None
        self.bridge_checked = False

    def _reader(self, spec):
        reader = self.rosbag.SequentialReader()
        reader.open(self.rosbag.StorageOptions(uri=str(spec.path), storage_id=spec.storage_id),
                    self.rosbag.ConverterOptions("", ""))
        return reader

    def topic_types(self, spec):
        reader = self._reader(spec)
        try:
            return {item.name: item.type for item in reader.get_all_topics_and_types()}
        finally:
            if hasattr(reader, "close"):
                reader.close()

    def messages(self, spec):
        reader = self._reader(spec)
        try:
            while reader.has_next():
                yield reader.read_next()
        finally:
            if hasattr(reader, "close"):
                reader.close()

    def deserialize(self, raw, typ):
        if typ in self.type_errors:
            raise RuntimeError(self.type_errors[typ])
        if typ not in self.types:
            try:
                self.types[typ] = self.get_message(typ)
            except Exception as exc:
                self.type_errors[typ] = str(exc)
                raise
        return self.deserialize_message(raw, self.types[typ])

    def _images(self):
        if self.cv is None:
            import cv2
            import numpy
            cv2.setNumThreads(self.opencv_threads)
            self.cv, self.np = cv2, numpy

    def _raw_image(self, msg, desired_encoding):
        self._images()
        if not self.bridge_checked:
            self.bridge_checked = True
            try:
                from cv_bridge import CvBridge
                self.bridge = CvBridge()
            except ImportError:
                pass
        if self.bridge is not None:
            return self.bridge.imgmsg_to_cv2(msg, desired_encoding=desired_encoding)
        # Common ROS image encodings need no cv_bridge. Respect row padding and
        # endianness; never reinterpret 32FC1 depth as 16-bit integer truth.
        encoding = str(msg.encoding).lower()
        formats = {"bgr8": ("u1", 3), "rgb8": ("u1", 3), "bgra8": ("u1", 4),
                   "rgba8": ("u1", 4), "mono8": ("u1", 1), "8uc1": ("u1", 1),
                   "16uc1": ("u2", 1), "mono16": ("u2", 1), "32fc1": ("f4", 1)}
        if encoding not in formats:
            raise ValueError(f"raw encoding {msg.encoding!r} requires cv_bridge")
        dtype_name, channels = formats[encoding]
        dtype = self.np.dtype((">" if msg.is_bigendian else "<") + dtype_name)
        width, height, step = int(msg.width), int(msg.height), int(msg.step)
        row_bytes = width * channels * dtype.itemsize
        if width <= 0 or height <= 0 or step < row_bytes or len(msg.data) < height * step:
            raise ValueError("invalid raw image dimensions/step/data length")
        raw = self.np.frombuffer(bytes(msg.data), dtype=self.np.uint8).reshape(-1)[:height * step]
        rows = raw.reshape(height, step)[:, :row_bytes].copy()
        image = rows.reshape(-1).view(dtype).reshape(height, width, channels)
        image = image.astype(dtype.newbyteorder("="), copy=False)
        if channels == 1:
            image = image[:, :, 0]
        if desired_encoding == "passthrough":
            return image
        convert = {"rgb8": self.cv.COLOR_RGB2BGR, "rgba8": self.cv.COLOR_RGBA2BGR,
                   "bgra8": self.cv.COLOR_BGRA2BGR, "mono8": self.cv.COLOR_GRAY2BGR,
                   "8uc1": self.cv.COLOR_GRAY2BGR}
        if encoding in convert:
            return self.cv.cvtColor(image, convert[encoding])
        if encoding != "bgr8":
            raise ValueError(f"{msg.encoding} is not an RGB video encoding")
        return image

    def decode_rgb(self, msg, typ):
        self._images()
        if typ == "sensor_msgs/msg/CompressedImage":
            result = self.cv.imdecode(self.np.frombuffer(bytes(msg.data), dtype=self.np.uint8), self.cv.IMREAD_COLOR)
        else:
            result = self._raw_image(msg, "bgr8")
        if result is None or len(result.shape) != 3 or result.shape[2] != 3 or result.dtype != self.np.uint8:
            raise ValueError("RGB decode did not produce a uint8 BGR image")
        return result

    def decode_depth(self, msg, typ):
        self._images()
        if typ == "sensor_msgs/msg/Image":
            if str(msg.encoding).upper() not in {"16UC1", "MONO16"}:
                raise ValueError(f"depth encoding {msg.encoding!r} is retained in bag; only 16UC1 PNG is exported")
            result = self._raw_image(msg, "passthrough")
        else:
            fmt = str(msg.format).lower()
            if "16uc1" not in fmt or "png" not in fmt:
                raise ValueError("compressed depth is not declared 16UC1 PNG; original remains in bag")
            payload = bytes(msg.data)
            offset = payload.find(b"\x89PNG\r\n\x1a\n", 0, 64)
            if offset < 0:
                raise ValueError("16UC1 compressedDepth PNG signature missing")
            result = self.cv.imdecode(self.np.frombuffer(payload[offset:], dtype=self.np.uint8), self.cv.IMREAD_UNCHANGED)
        if result is None or len(result.shape) != 2 or result.dtype != self.np.uint16:
            raise ValueError("depth decode did not produce an unchanged uint16 plane")
        return result

    def video_writer(self, path, fps, size):
        self._images()
        writer = self.cv.VideoWriter(str(path), self.cv.VideoWriter_fourcc(*"mp4v"), fps, size)
        if not writer.isOpened():
            writer.release()
            raise RuntimeError(f"mp4v encoder could not open {path}")
        return writer

    def write_depth(self, path, image):
        if not self.cv.imwrite(str(path), image):
            raise RuntimeError(f"cannot write depth PNG: {path}")

    def verify_video(self, path, expected_count, expected_fps, expected_size):
        """Check encoded container metadata and one decoded frame before commit."""
        capture = self.cv.VideoCapture(str(path))
        try:
            if not capture.isOpened():
                raise RuntimeError(f"encoded video cannot be opened: {path}")
            count = int(round(capture.get(self.cv.CAP_PROP_FRAME_COUNT)))
            fps = float(capture.get(self.cv.CAP_PROP_FPS))
            ok, frame = capture.read()
            if count != expected_count or not ok or frame is None:
                raise RuntimeError(f"encoded video frame count/decode mismatch: {path}")
            if not math.isclose(fps, expected_fps, rel_tol=0.002, abs_tol=0.002):
                raise RuntimeError(f"encoded video FPS differs from inferred clock: {fps} vs {expected_fps}")
            if (int(frame.shape[1]), int(frame.shape[0])) != expected_size:
                raise RuntimeError(f"encoder changed frame dimensions: {path}")
        finally:
            capture.release()


def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2, allow_nan=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


@contextmanager
def exclusive_lock(derived: Path):
    """Kernel lock is released after crashes; stale lock files never block retry."""
    with (derived / ".multimodal.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            if lock.seek(0, os.SEEK_END) == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("another multimodal derivation is running") from exc
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("another multimodal derivation is running") from exc
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def _line(handle, row):
    handle.write(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")


def _error(stats, field, exc):
    stats[field] = stats.get(field, 0) + 1
    stats.setdefault("first_" + field, f"{type(exc).__name__}: {exc}")


def _artifact_path(session, relative):
    path = (session / relative).resolve()
    if not path.is_relative_to((session / "derived").resolve()):
        raise ValueError("derived artifact escapes session/derived")
    return path


def _existing_manifest(session, source, options):
    path = session / "derived" / "multimodal.json"
    if not path.exists():
        return None
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("source") != source:
        raise RuntimeError("source bag identity changed; completed multimodal outputs are left untouched")
    if manifest.get("options") != vars(options) or manifest.get("deriver_version") != DERIVER_VERSION:
        raise RuntimeError("derivation options/version differ from completed outputs; use a new session copy")
    for artifact in manifest.get("artifacts", []):
        target = _artifact_path(session, artifact["path"])
        if not target.is_file() or target.stat().st_size != artifact["size"]:
            raise RuntimeError(f"completed artifact missing or changed: {artifact['path']}")
    if not manifest.get("artifacts"):
        raise RuntimeError("completed manifest has no artifact inventory")
    return manifest


def derive_session(session: Path, options: Options | None = None, runtime=None) -> dict:
    """Derive a closed source bag. Exceptions leave no new completion manifest."""
    options = options or Options()
    options.validate()
    session = Path(session).resolve()
    if not session.is_dir():
        raise ValueError(f"session directory does not exist: {session}")
    derived = session / "derived"
    if derived.exists() and (derived.is_symlink() or derived.resolve().parent != session):
        raise ValueError("session/derived must be a real directory within the session")
    derived.mkdir(exist_ok=True)
    with exclusive_lock(derived):
        qc = {"schema_version": SCHEMA_VERSION, "status": "running", "warnings": [],
              "source_bag_preserved": True, "availability": {role: "unknown" for role in EXPECTED_ROLES}}
        stage = None
        try:
            spec = bag_spec(session)
            source = input_identity(spec)
            existing = _existing_manifest(session, source, options)
            if existing is not None:
                return existing
            runtime = runtime or RosRuntime(options.opencv_threads)
            types = runtime.topic_types(spec)
            stats = {topic: {"topic": topic, "type": typ, "count": 0,
                              "role": topic_role(topic, typ), "decoded_count": 0,
                              "deserialize_errors": 0, "image_decode_errors": 0,
                              "derived_count": 0, "raw_preserved": True}
                     for topic, typ in types.items()}
            qc["topics"] = list(stats.values())
            clocks = {}
            sizes = {}
            origin = None
            end_ns = None
            for topic, raw, timestamp in runtime.messages(spec):
                timestamp = int(timestamp)
                origin = timestamp if origin is None else min(origin, timestamp)
                end_ns = timestamp if end_ns is None else max(end_ns, timestamp)
                if topic not in stats:
                    raise RuntimeError(f"bag message topic is missing from metadata: {topic}")
                item = stats[topic]
                item["count"] += 1
                try:
                    msg = runtime.deserialize(raw, types[topic])
                except Exception as exc:
                    _error(item, "deserialize_errors", exc)
                    continue
                item["decoded_count"] += 1
                role = topic_role(topic, types[topic], msg)
                if item["decoded_count"] > 1 and item["role"] != role:
                    raise RuntimeError(f"topic changes modality within the bag: {topic}")
                item["role"] = role
                if role.endswith("_rgb"):
                    try:
                        frame = runtime.decode_rgb(msg, types[topic])
                        size = (int(frame.shape[1]), int(frame.shape[0]))
                        if topic in sizes and sizes[topic] != size:
                            raise ValueError(f"image resolution changed from {sizes[topic]} to {size}")
                        sizes[topic] = size
                    except Exception as exc:
                        _error(item, "image_decode_errors", exc)
                        continue
                    clocks.setdefault(topic, FrameClock()).add(stamp_ns(msg), timestamp)
                    del frame
            if origin is None:
                raise RuntimeError("source bag has no messages; no complete derivation produced")
            if input_identity(spec) != source:
                raise RuntimeError("source bag changed during timing scan")
            stage = Path(tempfile.mkdtemp(prefix=".multimodal-stage-", dir=derived))
            qc["staging_directory"] = stage.relative_to(session).as_posix()
            qc["topics"] = list(stats.values())
            qc["time_origin_ns"] = origin
            atomic_json(derived / "multimodal_qc.json", qc)
            videos = {}
            used_names = set()
            for topic, clock in sorted(clocks.items()):
                name = camera_label(topic) + "_rgb"
                if name in used_names:
                    name += "_" + hashlib.sha256(topic.encode()).hexdigest()[:8]
                used_names.add(name)
                timing = clock.timing(options.fallback_fps)
                videos[topic] = {"path": f"derived/{name}.mp4", "label": camera_label(topic),
                                 "topic": topic, "codec": "mp4v", **timing,
                                 "start_offset_s": (clock.first["bag_timestamp_ns"] - origin) / 1e9,
                                 "start_bag_timestamp_ns": clock.first["bag_timestamp_ns"],
                                 "width": sizes[topic][0], "height": sizes[topic][1]}
                qc["warnings"].extend(f"{topic}: {warning}" for warning in timing["warnings"])
            streams = {role: {"path": f"derived/{role}.jsonl", "count": 0} for role in JSON_ROLES}
            frames_path = stage / "multimodal_frames.jsonl"
            depth_path = stage / "depth_frames.jsonl"
            depth_count = 0
            depth_topics = {}
            frame_ids = set()
            writers = {}
            encoded_clocks = {}
            second_counts = {topic: 0 for topic in stats}
            second_deserialized = {topic: 0 for topic in stats}
            try:
                with ExitStack() as stack:
                    handles = {role: stack.enter_context((stage / f"{role}.jsonl").open("w", encoding="utf-8")) for role in JSON_ROLES}
                    frames_out = stack.enter_context(frames_path.open("w", encoding="utf-8"))
                    depth_out = stack.enter_context(depth_path.open("w", encoding="utf-8"))
                    for topic, raw, timestamp in runtime.messages(spec):
                        timestamp = int(timestamp)
                        second_counts[topic] += 1
                        item = stats[topic]
                        try:
                            msg = runtime.deserialize(raw, types[topic])
                        except Exception:
                            continue
                        second_deserialized[topic] += 1
                        role = item["role"]
                        if role in JSON_ROLES:
                            row = data_row(topic, types[topic], role, msg, timestamp, origin)
                            _line(handles[role], row)
                            streams[role]["count"] += 1
                            item["derived_count"] += 1
                            if role == "trajectory":
                                frame_ids.add(row["frame_id"])
                        elif role.endswith("_rgb") and topic in videos:
                            try:
                                frame = runtime.decode_rgb(msg, types[topic])
                                if (int(frame.shape[1]), int(frame.shape[0])) != sizes[topic]:
                                    continue
                            except Exception:
                                continue
                            video = videos[topic]
                            if topic not in writers:
                                writers[topic] = runtime.video_writer(stage / Path(video["path"]).name, video["fps"], sizes[topic])
                            writers[topic].write(frame)
                            del frame
                            clock = encoded_clocks.setdefault(topic, FrameClock())
                            clock.add(stamp_ns(msg), timestamp)
                            row = message_row(topic, msg, timestamp, origin)
                            row.update(frame_index=clock.count - 1, video_path=video["path"])
                            _line(frames_out, row)
                            item["derived_count"] += 1
                        elif role == "depth" and options.depth_keyframe_interval_s > 0:
                            state = depth_topics.setdefault(topic, {"count": 0, "last_ns": None, "disabled": False})
                            if state["disabled"] or state["count"] >= options.depth_max_frames:
                                continue
                            if state["last_ns"] is not None and timestamp - state["last_ns"] < options.depth_keyframe_interval_s * 1e9:
                                continue
                            try:
                                depth = runtime.decode_depth(msg, types[topic])
                            except Exception as exc:
                                _error(item, "depth_export_errors", exc)
                                # Unsupported stream codecs would repeat the same error for every frame.
                                state["disabled"] = True
                                continue
                            slug = camera_label(topic) + "_" + hashlib.sha256(topic.encode()).hexdigest()[:8]
                            relative = f"depth/{slug}/{state['count']:06d}.png"
                            output = stage / relative
                            output.parent.mkdir(parents=True, exist_ok=True)
                            runtime.write_depth(output, depth)
                            del depth
                            row = message_row(topic, msg, timestamp, origin)
                            row.update(path="derived/" + relative, encoding="16UC1", lossless=True,
                                       source_encoding=str(getattr(msg, "encoding", getattr(msg, "format", ""))))
                            _line(depth_out, row)
                            state["count"] += 1
                            state["last_ns"] = timestamp
                            depth_count += 1
                            item["derived_count"] += 1
            finally:
                for writer in writers.values():
                    writer.release()
            for topic, clock in clocks.items():
                written = encoded_clocks.get(topic)
                if written is None or vars(clock) != vars(written):
                    raise RuntimeError(f"decoded video frames/timestamps changed between passes: {topic}")
                output = stage / Path(videos[topic]["path"]).name
                if not output.is_file() or output.stat().st_size == 0:
                    raise RuntimeError(f"video writer produced no output: {topic}")
                if hasattr(runtime, "verify_video"):
                    runtime.verify_video(output, clock.count, videos[topic]["fps"], sizes[topic])
            if any(second_counts[topic] != item["count"] or second_deserialized[topic] != item["decoded_count"] for topic, item in stats.items()):
                raise RuntimeError("message counts or decoding changed between passes")
            if input_identity(spec) != source:
                raise RuntimeError("source bag changed during derivation")
            for topic, item in stats.items():
                item["expected_role"] = expected_role(topic, item["role"])
                for field in ("deserialize_errors", "image_decode_errors", "depth_export_errors"):
                    if item.get(field):
                        qc["warnings"].append(f"{topic}: {item[field]} {field}; {item['first_' + field]}; source retained in raw/bag")
                if item["count"] == 0:
                    item["status"] = "absent"
                elif (item["deserialize_errors"] == item["count"] or
                      (item["role"].endswith("_rgb") and not item["derived_count"]) or
                      (item["role"] == "raw_only" and item["expected_role"] != "raw_only")):
                    item["status"] = "unknown"
                elif item["deserialize_errors"] or item["image_decode_errors"] or item.get("depth_export_errors"):
                    item["status"] = "partial"
                else:
                    item["status"] = "present"
                if item["role"] == "raw_only" and item["expected_role"] != "raw_only" and item["decoded_count"]:
                    qc["warnings"].append(f"{topic}: custom {item['type']} schema has no {item['expected_role']} converter; original messages retained in raw/bag")
            unidentified_cameras = any(item["role"].endswith("_rgb") and item["role"] not in EXPECTED_ROLES for item in stats.values())
            if unidentified_cameras:
                qc["warnings"].append("Some camera topics have unknown physical placement; labels retain topic names without assuming left/right wrist assignment.")
            availability = {}
            for role in EXPECTED_ROLES:
                matches = [item for item in stats.values() if item["expected_role"] == role]
                statuses = {item["status"] for item in matches}
                availability[role] = ("absent" if not statuses or statuses == {"absent"} else
                                      "partial" if "partial" in statuses or ("unknown" in statuses and "present" in statuses) else
                                      "present" if "present" in statuses else "unknown")
                if not statuses and role in {"left_wrist_rgb", "right_wrist_rgb"} and unidentified_cameras:
                    availability[role] = "unknown"
            qc.update(status="complete_with_warnings" if qc["warnings"] else "complete", availability=availability)
            qc.pop("staging_directory", None)
            streams["trajectory"]["frame_ids"] = sorted(frame_ids)
            manifest = {"schema_version": SCHEMA_VERSION, "deriver_version": DERIVER_VERSION,
                        "time_origin_ns": origin, "end_bag_timestamp_ns": end_ns,
                        "duration_s": (end_ns - origin) / 1e9,
                        "source": source, "options": vars(options), "source_bag": "raw/bag",
                        "topics": list(stats.values()), "videos": list(videos.values()), **streams,
                        "frames": {"path": "derived/multimodal_frames.jsonl", "count": sum(clock.count for clock in clocks.values())},
                        "depth": {"path": "derived/depth_frames.jsonl", "count": depth_count,
                                  "raw_path": "raw/bag", "keyframes_enabled": options.depth_keyframe_interval_s > 0,
                                  "encoding": "16UC1", "max_frames_per_topic": options.depth_max_frames},
                        "availability": availability, "warnings": qc["warnings"],
                        "timing_note": "JSONL t uses bag time. Video FPS uses the validated sensor clock, falling back to bag time; average CFR does not reproduce individual frame gaps.",
                        "qc_path": "derived/multimodal_qc.json"}
            atomic_json(stage / "multimodal_qc.json", qc)
            artifacts = []
            for path in sorted(stage.rglob("*")):
                if not path.is_file():
                    continue
                relative = path.relative_to(stage)
                destination = _artifact_path(session, "derived/" + relative.as_posix())
                destination.parent.mkdir(parents=True, exist_ok=True)
                artifacts.append({"path": "derived/" + relative.as_posix(), "size": path.stat().st_size})
                os.replace(path, destination)
            manifest["artifacts"] = artifacts
            atomic_json(derived / "multimodal.json", manifest)
            # The stage is created by this function and contains no source data.
            if stage.resolve().parent == derived.resolve() and stage.name.startswith(".multimodal-stage-"):
                try:
                    shutil.rmtree(stage)
                except OSError:
                    pass  # Completion is already committed; an empty staging directory is harmless.
            return manifest
        except Exception as exc:
            qc.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            # Existing completed results (including their QC) are immutable on
            # identity mismatch. Diagnostics for that attempt use another name.
            name = "multimodal_attempt_qc.json" if (derived / "multimodal.json").exists() else "multimodal_qc.json"
            atomic_json(derived / name, qc)
            raise


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--fallback-fps", type=float, default=15.0,
                        help="only for unusable clocks/one-frame streams; recorded as a warning")
    parser.add_argument("--depth-keyframe-interval-s", type=float, default=0.0,
                        help="0 disables PNG export; positive values export sampled lossless 16UC1 frames")
    parser.add_argument("--depth-max-frames", type=int, default=60, help="maximum depth PNGs per topic")
    parser.add_argument("--opencv-threads", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        result = derive_session(args.session, Options(args.fallback_fps, args.depth_keyframe_interval_s,
                                                       args.depth_max_frames, args.opencv_threads))
    except Exception as exc:
        print(f"multimodal derivation failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"status": "complete", "manifest": str(args.session / "derived" / "multimodal.json"),
                      "videos": len(result["videos"]), "warnings": result["warnings"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
