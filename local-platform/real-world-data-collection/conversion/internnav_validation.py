"""Validate the pinned NavArena InternNav v2.1 export and declared supervision.

This fully decodes every frame's media, one image at a time. Valid JPEGs may
contain camera padding after EOI; depth PNGs must retain 16-bit pixel integrity.
Schema compatibility does not claim pixel goals or expert global plans exist.
"""
from __future__ import annotations

import json
import math
from pathlib import Path, PurePosixPath
import re
from types import SimpleNamespace

import pyarrow as pa
import numpy as np
import pyarrow.parquet as pq
from PIL import Image, ImageFile

from internnav_upstream import upstream


def _require(condition, message):
    if not condition:
        raise ValueError("InternNav validation: " + message)


def _path(root, relative):
    spelling = str(relative)
    rel = PurePosixPath(spelling)
    _require(not rel.is_absolute() and ".." not in rel.parts and "\\" not in spelling,
             "output path is not a safe relative path")
    path = root.joinpath(*rel.parts)
    _require(path.resolve().is_relative_to(root), "output path escapes dataset")
    _require(path.is_file() and path.stat().st_size > 0, "missing or empty file: " + spelling)
    return path


def _json(root, relative):
    with _path(root, relative).open(encoding="utf-8") as stream:
        value = json.load(stream)
    _require(isinstance(value, dict), relative + " must contain an object")
    return value


def _jsonl(root, relative):
    with _path(root, relative).open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream if line.strip()]
    _require(rows and all(isinstance(row, dict) for row in rows), relative + " has no valid rows")
    return rows


def _finite(value, name, shape=None):
    try:
        result = np.asarray(value, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError("InternNav validation: nonnumeric " + name) from exc
    _require(bool(np.isfinite(result).all()), "nonfinite " + name)
    if shape is not None:
        _require(result.shape == shape, "wrong shape for " + name)
    return result


def _transform(value, name):
    matrix = _finite(value, name, (4, 4))
    _require(np.allclose(matrix[3], [0, 0, 0, 1], atol=1e-6), name + " is not homogeneous")
    rotation = matrix[:3, :3]
    _require(np.allclose(rotation.T @ rotation, np.eye(3), atol=2e-3)
             and abs(np.linalg.det(rotation) - 1) <= 2e-3, name + " is not a proper rotation")
    return matrix


def _base_poses(states):
    quaternion = states[:, 3:7]
    norm = np.linalg.norm(quaternion, axis=1)
    _require(np.allclose(norm, 1, atol=1e-3), "state quaternion is not unit length")
    x, y, z, w = (quaternion / norm[:, None]).T
    poses = np.tile(np.eye(4), (len(states), 1, 1))
    poses[:, 0, :3] = np.array([1 - 2*(y*y + z*z), 2*(x*y-z*w), 2*(x*z+y*w)]).T
    poses[:, 1, :3] = np.array([2*(x*y+z*w), 1 - 2*(x*x + z*z), 2*(y*z-x*w)]).T
    poses[:, 2, :3] = np.array([2*(x*z-y*w), 2*(y*z+x*w), 1 - 2*(x*x + y*y)]).T
    poses[:, :3, 3] = states[:, :3]
    return poses


def _capabilities(value, label):
    _require(value.get("training_ready") is True, label + " is not training ready")
    capabilities = value.get("training_capabilities")
    _require(isinstance(capabilities, list) and capabilities == ["continuous_control_bc"],
             label + " must explicitly scope readiness to continuous_control_bc")
    _require(value.get("training_readiness_scope") == "declared_capabilities_only",
             label + " readiness scope is not declared")
    unsupported = value.get("unsupported_capabilities")
    _require(isinstance(unsupported, list)
             and {"pixel_goal", "critic", "expert_global_plan"}.issubset(set(unsupported)),
             label + " must declare unsupported pixel/critic/expert-plan supervision")


def _image(root, relative, feature, is_depth):
    path = _path(root, relative)
    expected = feature.get("shape")
    _require(isinstance(expected, list) and len(expected) == 3
             and all(type(x) is int and x > 0 for x in expected), "invalid image shape")
    _require(expected[2] == (1 if is_depth else 3), "invalid image channel count")
    if is_depth:
        with path.open("rb") as stream:
            header = stream.read(26)
        _require(len(header) == 26 and header[:8] == b"\x89PNG\r\n\x1a\n"
                 and header[12:16] == b"IHDR" and header[24] == 16 and header[25] == 0,
                 "depth must be a grayscale 16-bit PNG: " + relative)
    # Fail closed if a caller enabled Pillow's permissive truncation handling.
    # Do not change this process-global setting during concurrent validation.
    _require(not ImageFile.LOAD_TRUNCATED_IMAGES, "strict image decoding is disabled")
    depth_statistics = None
    try:
        with Image.open(path) as image:
            _require(image.format == ("PNG" if is_depth else "JPEG"), "wrong image encoding: " + relative)
            _require(list(image.size) == [expected[1], expected[0]], "image size mismatch: " + relative)
            if is_depth:
                image.load()
                values = np.asarray(image)
                _require(values.ndim == 2 and values.dtype.kind in "ui"
                         and values.min() >= 0 and values.max() <= 65535,
                         "depth pixels are not uint16 millimeter-compatible values")
                valid = values[values != 0]
                depth_statistics = {'frame_count': 1, 'total_count': int(values.size),
                                    'valid_count': int(valid.size), 'empty_frame_count': int(not valid.size),
                                    'min_mm': int(valid.min()) if valid.size else None,
                                    'max_mm': int(valid.max()) if valid.size else None}
            else:
                _require(image.mode == "RGB", "RGB feature is not a three-channel JPEG")
                # verify() only checks JPEG headers. Fully decode with strict
                # Pillow defaults; camera padding after the EOI is legal and
                # must not be confused with a genuinely truncated bitstream.
                image.load()
    except (OSError, SyntaxError) as exc:
        raise ValueError("InternNav validation: truncated or corrupt image: " + relative) from exc
    return depth_statistics


def _stats(actual, expected):
    _require(isinstance(actual, dict), "episode stats are absent")
    for field, values in expected.items():
        _require(field in actual and isinstance(actual[field], dict), "missing stats for " + field)
        for metric, reference in values.items():
            observed = _finite(actual[field].get(metric), "stats " + field + "." + metric)
            reference = np.asarray(reference)
            _require(observed.shape == reference.shape and np.allclose(observed, reference, rtol=2e-5, atol=2e-5),
                     "incorrect stats for " + field + "." + metric)


def _declared_missing(report, extensions, fields):
    for metadata, label in ((report, "QC report"), (extensions, "info extensions")):
        missing = metadata.get("missing_fields", [])
        _require(isinstance(missing, list) and set(fields).issubset(set(missing)),
                 label + " must explicitly declare missing " + ", ".join(fields))


def _null_pose(value):
    """Nested null elements retain Arrow's fixed [4][4] list dimensions."""
    return (isinstance(value, list) and len(value) == 4
            and all(isinstance(row, list) and len(row) == 4
                    and all(item is None for item in row) for row in value))


def _camera_info(value, label, expected_size=None):
    _require(isinstance(value, dict), label + " CameraInfo is required for depth registration")
    _require(all(type(value.get(key)) is int and value[key] > 0 for key in ("width", "height")),
             label + " CameraInfo dimensions are invalid")
    if expected_size:
        _require((value["width"], value["height"]) == expected_size,
                 label + " CameraInfo dimensions disagree with RGB view")
    matrix = _finite(value.get("k"), label + " CameraInfo K", (9,)).reshape(3, 3)
    _require(matrix[0, 0] > 0 and matrix[1, 1] > 0
             and np.allclose(matrix[2], [0, 0, 1], atol=1e-6), label + " CameraInfo K is invalid")
    _finite(value.get("d", []), label + " CameraInfo distortion")
    for key, count in (("r", 9), ("p", 12)):
        if key in value:
            _finite(value[key], label + " CameraInfo " + key, (count,))
    _require(isinstance(value.get("frame_id"), str) and value["frame_id"].strip(),
             label + " CameraInfo frame_id is absent")
    return matrix


def _pose_sidecar_schema():
    """The dynamic TF audit is deliberately a fixed, typed interchange file."""
    matrix = pa.list_(pa.list_(pa.float64(), 4), 4)
    return pa.schema([
        pa.field("episode_index", pa.int64()),
        pa.field("frame_index", pa.int64()),
        pa.field("camera", pa.string()),
        pa.field("timestamp_ns", pa.int64()),
        pa.field("base_pose", matrix),
        pa.field("extrinsic", matrix),
        pa.field("pose", matrix),
    ])


def _pose_sidecar(root, relative):
    """Read and strongly validate the per-frame TF provenance table.

    The table is not trusted merely because it is present: every matrix and
    timestamp is checked again against the episode rows below.
    """
    table = pq.read_table(_path(root, relative))
    _require(table.schema.equals(_pose_sidecar_schema(), check_metadata=False),
             "camera pose sidecar schema differs from the fixed TF audit schema")
    rows = table.to_pylist()
    _require(rows, "camera pose sidecar is empty")
    for row in rows:
        _require(type(row.get("episode_index")) is int and row["episode_index"] >= 0,
                 "camera pose sidecar episode_index is invalid")
        _require(type(row.get("frame_index")) is int and row["frame_index"] >= 0,
                 "camera pose sidecar frame_index is invalid")
        _require(isinstance(row.get("camera"), str) and row["camera"],
                 "camera pose sidecar camera is invalid")
        _require(type(row.get("timestamp_ns")) is int and row["timestamp_ns"] >= 0,
                 "camera pose sidecar timestamp_ns is invalid")
        for key in ("base_pose", "extrinsic", "pose"):
            _transform(row.get(key), "camera pose sidecar " + key)
    keys = [(row["episode_index"], row["frame_index"], row["camera"]) for row in rows]
    _require(len(set(keys)) == len(keys), "camera pose sidecar has duplicate frame keys")
    return {(row["episode_index"], row["frame_index"], row["camera"]): row for row in rows}


def _validate_pose_provenance(info, extensions, cameras, sidecar, episodes, episode_rows,
                              base_poses, timestamps, episode_index, names):
    """Validate dynamic/static per-frame pose records for one episode."""
    dynamic = {camera["name"] for camera in cameras if camera.get("pose_mode") == "dynamic_tf"}
    static_with_sidecar = {camera["name"] for camera in cameras
                           if camera.get("pose_mode") == "static_tf"}
    if not dynamic and not static_with_sidecar:
        # Compatibility path for older static exports with no audit sidecar.
        return
    _require(sidecar is not None, "camera pose sidecar is required for explicit pose_mode metadata")
    provenance = extensions.get("camera_pose_provenance", {})
    _require(isinstance(provenance, dict), "camera pose provenance metadata is absent")
    _require(provenance.get("path") == "meta/camera_poses.parquet"
             and provenance.get("coordinate_frame") == "odom"
             and provenance.get("timestamp_source") == "rgb_header_stamp",
             "camera pose provenance does not describe odom/RGB-header coordinates")
    _require(type(provenance.get("sync_tolerance_ms")) in (int, float)
             and math.isfinite(float(provenance["sync_tolerance_ms"]))
             and 0 < float(provenance["sync_tolerance_ms"]) <= 60.0,
             "camera pose provenance sync tolerance is invalid")
    anchor = provenance.get("anchor_timestamp_ns")
    _require(type(anchor) is int and anchor >= 0, "camera pose provenance anchor timestamp is invalid")
    camera_names = {camera.get("name") for camera in cameras if camera.get("pose_available") is not False}
    _require(camera_names == dynamic | static_with_sidecar,
             "pose_mode metadata must cover every calibrated camera")
    _require(set(names) >= camera_names, "pose sidecar camera is not declared in camera_config")
    expected_keys = set()
    tolerance_ns = int(float(provenance["sync_tolerance_ms"]) * 1e6)
    for row in episode_rows:
        frame = row["frame_index"]
        expected_time = anchor + int(round(float(row["timestamp"]) * 1e9))
        for name in sorted(camera_names):
            key = (episode_index, frame, name)
            _require(key in sidecar, "camera pose sidecar is missing a frame")
            audit = sidecar[key]
            expected_keys.add(key)
            _require(abs(int(audit["timestamp_ns"]) - expected_time) <= tolerance_ns,
                     "camera pose timestamp is not synchronized to the RGB header timeline")
            base = _transform(audit["base_pose"], "camera base pose")
            extrinsic = _transform(audit["extrinsic"], "camera per-frame extrinsic")
            pose = _transform(audit["pose"], "camera per-frame pose")
            _require(np.allclose(base, base_poses[frame], rtol=1e-5, atol=2e-4),
                     "camera pose sidecar base pose disagrees with recorded odometry")
            _require(np.allclose(pose, base @ extrinsic, rtol=1e-5, atol=2e-4),
                     "camera pose sidecar pose disagrees with base pose and extrinsic")
            if name in static_with_sidecar:
                camera = next(camera for camera in cameras if camera["name"] == name)
                _require(camera.get("extrinsic") is not None,
                         "static camera sidecar requires a configured extrinsic")
                configured = _transform(camera["extrinsic"], "static camera extrinsic")
                _require(np.allclose(extrinsic, configured, rtol=1e-5, atol=2e-4),
                         "static camera sidecar extrinsic changes across frames")
            parquet_pose = episode_rows[frame]["pose." + name]
            _require(np.allclose(np.asarray(parquet_pose, dtype=np.float64), pose,
                                 rtol=1e-5, atol=2e-4),
                     "camera pose sidecar disagrees with Parquet pose")
    _require(expected_keys == {(key[0], key[1], key[2]) for key in sidecar
                               if key[0] == episode_index and key[2] in camera_names},
             "camera pose sidecar contains unexpected frame rows")
    for camera in cameras:
        if camera.get("pose_mode") == "dynamic_tf":
            _require(camera.get("extrinsic") is None
                     and camera.get("extrinsic_source") == "recorded_dynamic_tf"
                     and camera.get("per_frame_extrinsics") == "meta/camera_poses.parquet",
                     "dynamic camera must keep extrinsic null and point to the TF sidecar")
            policy = camera.get("tf_policy")
            _require(isinstance(policy, dict) and isinstance(policy.get("id"), str) and policy["id"],
                     "dynamic camera tf_policy is missing")
            _require(isinstance(camera.get("tf_path"), list) and camera["tf_path"],
                     "dynamic camera tf_path audit is missing")


def validate_export(output):
    """Return qc/report.json only after a complete structural/media validation."""
    root = Path(output).resolve()
    api = upstream()
    report = _json(root, "qc/report.json")
    _require(report.get("export_schema") == "internnav-v2.1", "wrong export_schema")
    _capabilities(report, "QC report")
    _require(report.get("quality", {}).get("has_image") is True, "QC report has no usable images")
    _require(not report.get("parquet_error") and not report.get("decode_error_count", 0)
             and not report.get("image_warning_count", 0), "converter reported data errors")
    info = _json(root, "meta/info.json")
    _require(info.get("codebase_version") == "v2.1", "wrong codebase_version")
    extensions = info.get("navarena_extensions", {})
    _capabilities(extensions, "info extensions")
    _require("lidar" in extensions.get("missing_fields", []), "missing lidar must be explicitly declared")
    pixel_report = report.get("pixel_goal_provenance") or {}
    pixel_info = extensions.get("pixel_goal_provenance") or {}
    pixel_applied = pixel_report.get("status") == "applied"
    if pixel_applied:
        _require(pixel_info.get("status") == "applied",
                 "pixel-goal provenance differs between QC report and info")
        _require(isinstance(pixel_info.get("camera_view"), str)
                 and isinstance(pixel_info.get("frame_index"), int)
                 and isinstance(pixel_info.get("x"), int)
                 and isinstance(pixel_info.get("y"), int),
                 "applied pixel-goal provenance is incomplete")
        _require(pixel_report == pixel_info,
                 "pixel-goal provenance differs between QC report and info")
        world = pixel_info.get("world_coordinate")
        if pixel_info.get("world_coordinate_status") == "applied":
            _require(isinstance(world, dict), "applied world-coordinate provenance is incomplete")
            _require(world.get("world_frame") == "odom"
                     and world.get("coordinate_frame") == "odom"
                     and world.get("coordinate_unit") == "meters",
                     "world-coordinate frame/unit must be odom/meters")
            values = world.get("world_xyz_m")
            valid_world_xyz = False
            if isinstance(values, list) and len(values) == 3:
                try:
                    valid_world_xyz = bool(np.isfinite(np.asarray(values, dtype=np.float64)).all())
                except (TypeError, ValueError):
                    valid_world_xyz = False
            _require(valid_world_xyz, "world-coordinate xyz must contain three finite values")
            _require(isinstance(world.get("depth_mm"), int) and world["depth_mm"] > 0,
                     "world-coordinate depth must be a positive millimetre integer")
        elif world is not None:
            _require(pixel_info.get("world_coordinate_status") == "not_applied",
                     "world-coordinate status is invalid")
        object_extension = extensions.get("object_points")
        if object_extension is not None:
            _require(pixel_info.get("world_coordinate_status") == "applied"
                     and object_extension.get("path") == "meta/object_points.jsonl"
                     and object_extension.get("coordinate_frame") == "odom"
                     and object_extension.get("coordinate_unit") == "meters",
                     "object-point extension is incomplete")
            records = _jsonl(root, "meta/object_points.jsonl")
            _require(len(records) == 1 and records[0].get("coordinate_frame") == "odom"
                     and records[0].get("world_xyz_m") == world.get("world_xyz_m"),
                     "object-point sidecar disagrees with pixel-goal provenance")
    reference_extension = extensions.get("reference_paths", {})
    _require(reference_extension.get("path") == "meta/reference_paths.parquet"
             and reference_extension.get("coordinate_frame") == "odom"
             and reference_extension.get("semantics") == "recorded_trajectory"
             and reference_extension.get("format") == "xyzt",
             "reference path extension must describe recorded odometry, not an expert plan")
    fps = _finite(info.get("fps"), "fps")
    _require(fps.shape == () and fps > 0, "fps must be positive")
    cameras = _json(root, "meta/camera_config.json").get("cameras")
    _require(isinstance(cameras, list) and cameras, "no training cameras")
    names, views, extrinsics, unknown_poses = set(), [], {}, set()
    unknown_geometry = False
    for camera in cameras:
        name = camera.get("name")
        _require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name)
                 and name not in names, "invalid or duplicate camera name")
        names.add(name)
        pose_available = camera.get("pose_available", True)
        _require(type(pose_available) is bool, "pose_available must be explicit boolean")
        pose_mode = camera.get("pose_mode")
        if pose_mode is not None:
            _require(pose_mode in {"dynamic_tf", "static_tf"},
                     "unsupported camera pose_mode: " + str(pose_mode))
        if pose_available:
            if pose_mode == "dynamic_tf":
                _require(camera.get("extrinsic") is None
                         and camera.get("extrinsic_source") == "recorded_dynamic_tf",
                         "dynamic camera extrinsic must be null with recorded TF provenance: " + name)
            else:
                _require(camera.get("extrinsic_source") in {"recorded_tf", "calibrated"},
                         "camera lacks explicit true-calibration provenance: " + name)
                extrinsics[name] = _transform(camera.get("extrinsic"), "camera extrinsic " + name)
                if pose_mode == "static_tf":
                    _require(camera.get("per_frame_extrinsics") in (None, "meta/camera_poses.parquet")
                             or isinstance(camera.get("per_frame_extrinsics"), str),
                             "static camera per-frame extrinsic metadata is invalid")
        else:
            _require("extrinsic" in camera and camera["extrinsic"] is None
                     and camera.get("extrinsic_source") == "unresolved_recorded_tf",
                     "unknown camera extrinsic must be null with unresolved TF provenance")
            _declared_missing(report, extensions, ["pose." + name, "extrinsic." + name])
            unknown_poses.add(name)
            unknown_geometry = True
        for dimension in ("width", "height"):
            _require(type(camera.get(dimension)) is int and camera[dimension] > 0,
                     "invalid camera " + dimension)
        intrinsics_available = camera.get("intrinsics_available", True)
        _require(type(intrinsics_available) is bool, "intrinsics_available must be boolean")
        if intrinsics_available:
            intrinsics = _finite([camera.get(key) for key in ("fx", "fy", "cx", "cy")], "camera intrinsics", (4,))
            _require(intrinsics[0] > 0 and intrinsics[1] > 0, "camera focal lengths must be positive")
            _finite(camera.get("distortion_coefficients", []), "camera distortion")
        else:
            _require(all(key in camera and camera[key] is None for key in ("fx", "fy", "cx", "cy")),
                     "unknown camera intrinsics must be explicitly null")
            _declared_missing(report, extensions, ["camera_info." + name])
            unknown_geometry = True
        if camera.get("render_depth"):
            alignment = camera.get("depth_alignment")
            if alignment == "registered_to_rgb":
                # Base->camera ambiguity does not imply that the independently
                # calibrated depth->RGB transform is unavailable.
                _require(intrinsics_available, "registered depth requires known RGB intrinsics")
                _transform(camera.get("T_rgb_depth"), "T_rgb_depth")
                rgb_matrix = _camera_info(camera.get("camera_info"), "RGB", (camera["width"], camera["height"]))
                _camera_info(camera.get("depth_camera_info"), "depth")
                _require(np.allclose([rgb_matrix[0, 0], rgb_matrix[1, 1], rgb_matrix[0, 2], rgb_matrix[1, 2]],
                                    intrinsics, atol=1e-5), "registered RGB CameraInfo disagrees with view intrinsics")
            elif not pose_available or not intrinsics_available:
                _require(alignment == "native_unregistered",
                         "uncalibrated depth must be identified as native_unregistered or validly registered_to_rgb")
            if alignment == "native_unregistered" and camera.get("depth_camera_info") is not None:
                _camera_info(camera["depth_camera_info"], "native depth")
        views.append(SimpleNamespace(**camera))
    if unknown_geometry:
        for metadata, label in ((report, "QC report"), (extensions, "info extensions")):
            _require({"camera_pose", "calibrated_rgbd_geometry"}.issubset(
                set(metadata.get("unsupported_capabilities", []))),
                label + " must disable camera-pose/calibrated-RGBD capabilities")
    features = info.get("features")
    _require(isinstance(features, dict), "info features are absent")
    rgb = [view for view in views if getattr(view, "render_rgb", False)]
    depth = [view for view in views if getattr(view, "render_depth", False)]
    _require(rgb, "at least one recorded RGB camera is required")
    expected_features = api._build_info(total_episodes=1, total_frames=1, total_chunks=1,
        total_images=1, fps=1, splits={"train": "0:1"}, camera_views=views,
        rgb_image_views=rgb, depth_image_views=depth)["features"]
    image_keys = {key for key in expected_features if key.startswith("observation.images.")}
    actual_image_keys = {key for key in features if key.startswith("observation.images.")}
    _require(image_keys == actual_image_keys, "image features disagree with camera views")
    for key, expected in expected_features.items():
        feature = features.get(key, {})
        _require(feature.get("dtype") == expected["dtype"], "wrong feature dtype: " + key)
        if key.startswith("observation.images.depth."):
            # Recorded depth can have a different resolution from the RGB
            # stream sharing its camera view; every depth image is checked.
            _require(feature.get("names") == ["height", "width", "depth_mm"], "depth units are not declared as millimeters")
            view = next(view for view in views if key == "observation.images.depth." + view.name)
            if getattr(view, "depth_alignment", None) == "registered_to_rgb":
                _require(feature.get("shape") == [view.height, view.width, 1],
                         "registered depth resolution must equal RGB resolution")
            elif getattr(view, "depth_alignment", None) == "native_unregistered" and getattr(view, "depth_camera_info", None):
                native = view.depth_camera_info
                _require(feature.get("shape") == [native["height"], native["width"], 1],
                         "native depth resolution differs from its CameraInfo")
        else:
            _require(feature.get("shape") == expected["shape"], "wrong feature shape: " + key)
    episodes = _jsonl(root, "meta/episodes.jsonl")
    tasks = _jsonl(root, "meta/tasks.jsonl")
    stats = _jsonl(root, "meta/episodes_stats.jsonl")
    pose_modes = {camera.get("pose_mode") for camera in cameras}
    needs_pose_sidecar = bool(pose_modes & {"dynamic_tf", "static_tf"})
    pose_provenance = extensions.get("camera_pose_provenance", {})
    sidecar = None
    if needs_pose_sidecar:
        _require(pose_provenance.get("path") == "meta/camera_poses.parquet",
                 "pose_mode cameras require camera pose provenance path")
        sidecar = _pose_sidecar(root, pose_provenance["path"])
        episode_ids = {row.get("episode_index") for row in episodes}
        _require({key[0] for key in sidecar}.issubset(episode_ids),
                 "camera pose sidecar contains an unknown episode")
    _require([row.get("episode_index") for row in episodes] == list(range(len(episodes))), "episode indices are not contiguous")
    task_by_index = {row.get("task_index"): row for row in tasks}
    _require(len(task_by_index) == len(tasks)
             and all(type(key) is int and key >= 0 and str(value.get("task") or "").strip()
                     for key, value in task_by_index.items()), "tasks are empty or have invalid indices")
    stats_by_index = {row.get("episode_index"): row.get("stats") for row in stats}
    _require(len(stats_by_index) == len(episodes) == len(stats), "episode stats count differs")
    reference_table = pq.read_table(_path(root, "meta/reference_paths.parquet"))
    _require(reference_table.schema.equals(api._REFERENCE_PATH_SCHEMA), "reference path schema differs from upstream")
    references = reference_table.to_pylist()
    reference_by_index = {row["episode_index"]: row for row in references}
    _require(len(reference_by_index) == len(references) == len(episodes), "reference paths count differs")
    frame_count, image_count = 0, 0
    measured_depth = {}
    schema = api._episode_schema(views)
    data_template, image_template = info.get("data_path"), info.get("image_path")
    _require(isinstance(data_template, str) and isinstance(image_template, str), "missing data/image templates")
    for episode in episodes:
        episode_index, length = episode["episode_index"], episode.get("length")
        _require(type(length) is int and length > 0, "empty episode")
        chunk = episode_index // 1000
        data_relative = data_template.format(episode_chunk=chunk, chunk_index=chunk, episode_index=episode_index)
        table = pq.read_table(_path(root, data_relative))
        _require(table.schema.equals(schema), "Parquet schema differs from pinned NavArena schema")
        _require(table.num_rows == length, "Parquet row count differs from episode length")
        rows = table.to_pylist()
        _require([row["frame_index"] for row in rows] == list(range(length)), "frame indices are not contiguous")
        _require([row["index"] for row in rows] == list(range(frame_count, frame_count + length)), "global indices are not contiguous")
        _require(all(row["episode_index"] == episode_index and row["task_index"] in task_by_index for row in rows), "invalid episode/task index")
        _require(len({row["task_index"] for row in rows}) == 1, "an episode has inconsistent task indices")
        timestamps = _finite([row["timestamp"] for row in rows], "timestamps", (length,))
        _require(abs(timestamps[0]) <= 1e-5 and bool((np.diff(timestamps) > 0).all()), "timestamps must start at zero and strictly increase")
        states = _finite([row["observation.state"] for row in rows], "observation.state", (length, 9))
        actions = _finite([row["action.continuous"] for row in rows], "action.continuous", (length, 2))
        _require(np.allclose(actions, states[:, 7:9], atol=1e-5), "continuous actions disagree with state velocities")
        _require(all(row["action"] in {-1, 1, 2, 3} for row in rows), "unsupported discrete compatibility action")
        lidar = _finite([row["lidar"] for row in rows], "lidar", (length, 36))
        _require(np.all(lidar == 0), "unexpected non-placeholder lidar without a declared source")
        base_poses = _base_poses(states)
        for view in views:
            if view.name in unknown_poses:
                _require(all(_null_pose(row["pose." + view.name]) for row in rows),
                         "unknown camera pose must contain only nested nulls, not fabricated values")
                _require("pose." + view.name not in stats_by_index.get(episode_index, {}),
                         "unknown camera pose must not have fabricated statistics")
            elif view.name in {camera.get("name") for camera in cameras if camera.get("pose_mode") == "dynamic_tf"}:
                # Dynamic TF is checked against the typed sidecar below. Do
                # not substitute a static extrinsic or an identity matrix.
                poses = _finite([row["pose." + view.name] for row in rows],
                                "pose." + view.name, (length, 4, 4))
            else:
                poses = _finite([row["pose." + view.name] for row in rows], "pose." + view.name, (length, 4, 4))
                _require(np.allclose(poses, base_poses @ extrinsics[view.name], rtol=1e-5, atol=2e-4), "camera poses disagree with base pose and calibration")
            goal_key, relative_key = "goal." + view.name, "relative_goal_frame_id." + view.name
            for row_index, row in enumerate(rows):
                is_annotated = (pixel_applied and view.name == pixel_info.get("camera_view")
                                and row_index == pixel_info.get("frame_index"))
                if is_annotated:
                    _require(row[goal_key] == [pixel_info["x"], pixel_info["y"]]
                             and row[relative_key] == row_index,
                             "pixel-goal row disagrees with its provenance")
                else:
                    _require(row[goal_key] == [-1, -1] and row[relative_key] == -1,
                             "pixel-goal placeholders must remain explicitly unavailable")
        if needs_pose_sidecar:
            _validate_pose_provenance(info, extensions, cameras, sidecar, episodes, rows,
                                      base_poses, timestamps, episode_index, names)
        for row in rows:
            _require(row["goal_type"] in {"position", "object"}, "goal type is not PointNav/ObjectNav")
            if row["goal_type"] == "object":
                _require(bool(row["goal_object_category"]), "ObjectNav category is absent")
                _require(all(row[key] is None for key in ("goal_position_x", "goal_position_y", "goal_position_z")), "ObjectNav must not label robot stop pose as object coordinates")
            for key, value in row.items():
                if isinstance(value, float):
                    _require(math.isfinite(value), "nonfinite field " + key)
            for key in image_keys:
                relative = image_template.format(episode_chunk=chunk, chunk_index=chunk, episode_index=episode_index,
                    frame_index=row["frame_index"], image_key=key, image_extension="png" if ".depth." in key else "jpg")
                measured = _image(root, relative, features[key], ".depth." in key)
                if measured is not None:
                    name = key.removeprefix('observation.images.depth.')
                    aggregate = measured_depth.setdefault(name, {'frame_count': 0, 'total_count': 0,
                        'valid_count': 0, 'empty_frame_count': 0, 'min_mm': None, 'max_mm': None})
                    for count_key in ('frame_count', 'total_count', 'valid_count', 'empty_frame_count'):
                        aggregate[count_key] += measured[count_key]
                    if measured['valid_count']:
                        aggregate['min_mm'] = min(aggregate['min_mm'] or 65535, measured['min_mm'])
                        aggregate['max_mm'] = max(aggregate['max_mm'] or 0, measured['max_mm'])
                image_count += 1
        known_views = [view for view in views if view.name not in unknown_poses]
        expected_stats = api._episode_stats(episode_index, rows, known_views)["stats"]
        for name in unknown_poses:
            for field in ("goal." + name, "relative_goal_frame_id." + name):
                expected_stats[field] = api._numeric_stats(np.asarray([row[field] for row in rows], dtype=np.float64))
        _stats(stats_by_index.get(episode_index), expected_stats)
        reference = reference_by_index[episode_index]
        _require(reference["episode_id"] == episode.get("episode_id"), "reference path episode identity differs")
        _require(reference["reference_path_source"] == "recorded_odom"
                 and reference["reference_path_planner"] == "none"
                 and reference["reference_path_coordinate_frame"] == "odom", "recorded path must not claim expert-plan provenance")
        points = _finite(reference["reference_path"], "reference_path", (length, 4))
        _require(reference["reference_path_num_points"] == length
                 and np.allclose(points[:, :3], states[:, :3], rtol=1e-5, atol=1e-4)
                 and np.allclose(points[:, 3], timestamps, atol=1e-5), "reference path differs from recorded poses/timestamps")
        path_length = float(np.linalg.norm(np.diff(points[:, :3], axis=0), axis=1).sum())
        _require(math.isclose(reference["reference_path_length_m"], path_length, rel_tol=1e-4, abs_tol=1e-4), "reference path length differs")
        frame_count += length
    _require(info.get("total_episodes") == len(episodes) and info.get("total_frames") == frame_count
             and info.get("total_tasks") == len(tasks) and info.get("total_images") == image_count
             and info.get("total_chunks") == (len(episodes) - 1) // 1000 + 1
             and info.get("chunks_size") == 1000, "info dataset counts differ from output")
    _require(report.get("frame_count") == frame_count, "QC report frame count differs")
    if 'depth_quality' in report:
        quality = report['depth_quality']
        _require(isinstance(quality, dict) and quality.get('schema') == 'internnav-depth-quality/1'
                 and quality.get('unit') == 'millimeters' and quality.get('invalid_value') == 0,
                 'invalid depth quality declaration')
        declared = quality.get('cameras')
        _require(isinstance(declared, list) and len(declared) == len(measured_depth)
                 and all(isinstance(item, dict) for item in declared), 'depth quality camera count differs')
        by_name = {item.get('name'): item.get('exported') for item in declared}
        _require(set(by_name) == set(measured_depth), 'depth quality camera names differ')
        for name, observed in measured_depth.items():
            _require(observed['valid_count'] > 0, 'all-zero depth stream: ' + name)
            exported = by_name[name]
            _require(isinstance(exported, dict), 'missing exported depth statistics: ' + name)
            _require(all(exported.get(key) == value for key, value in observed.items()),
                     'depth quality statistics differ from PNG pixels: ' + name)
            ratio = observed['valid_count'] / observed['total_count']
            _require(isinstance(exported.get('valid_ratio'), (float, int))
                     and math.isclose(exported['valid_ratio'], ratio, rel_tol=1e-9, abs_tol=1e-12),
                     'depth valid ratio differs from PNG pixels: ' + name)
        preview = quality.get('preview', {})
        _require(preview == {'manifest': 'qc/depth_preview/manifest.json',
                            'viewer': 'qc/depth_preview/index.html', 'preview_only': True},
                 'depth preview path or purpose is invalid')
        manifest = _json(root, preview['manifest'])
        _require(manifest.get('schema') == 'internnav-depth-preview/1' and manifest.get('preview_only') is True
                 and manifest.get('depth_data_unchanged') is True and manifest.get('cameras') == declared_preview_cameras(quality),
                 'depth preview manifest differs from depth quality report')
        _path(root, preview['viewer'])
    return report


def declared_preview_cameras(quality):
    """The auxiliary manifest is sorted by camera name, independent of RGB order."""
    return sorted((item['exported'] for item in quality['cameras']), key=lambda item: item['name'])
