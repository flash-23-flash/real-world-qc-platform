"""Project native depth annotations without treating them as RGB pixels."""
import copy
import math
import numpy as np
from internnav_sensor import _camera_info, _cv2, world_point_from_rgb_pixel


def apply_depth_pixel_goal(rows, cameras, annotation, pairs, *, start_seconds, sample_hz, apply_rgb, decode_depth):
    raw = (annotation.get("qc_annotation") or {}).get("pixel_goal") or {}
    topic = raw.get("camera")
    matches = [c for c in cameras if c.get("depth_topic") == topic]
    if not matches and "depth" not in str(topic).lower():
        return None  # Existing RGB annotations retain their original behavior.
    audit = {"status": "not_applied", "camera": topic, "input_pixel_goal": copy.deepcopy(raw),
             "input_coordinate_space": "native_depth_pixels"}
    try:
        if len(matches) != 1:
            raise ValueError("depth_topic_does_not_match_one_recorded_camera")
        camera = matches[0]
        if not rows or len(rows) != len(pairs):
            raise ValueError("no_matching_retained_frames")
        if camera.get("depth_info") is None or camera.get("info") is None or camera.get("depth_transform") is None:
            raise ValueError("depth_to_rgb_calibration_unavailable")
        timestamp = float(raw["timestamp_s"])
        x, y = float(raw["x"]), float(raw["y"])
        if not all(math.isfinite(v) for v in (timestamp, x, y)):
            raise ValueError("nonfinite_depth_pixel")
        target = timestamp - float(start_seconds)
        index = min(range(len(rows)), key=lambda i: abs(float(rows[i]["timestamp"]) - target))
        if abs(float(rows[index]["timestamp"]) - target) > max(.5 / sample_hz, .02) + 1e-6:
            raise ValueError("depth_click_has_no_matching_retained_frame")
        item = pairs[index][1][topic]
        # Native pixels must be read from the clicked depth frame, not an
        # adjacent image of a moving object. Refuse a temporal substitution.
        header = item["message"]["header"]
        stamp = header.get("stamp", {})
        actual_ns = int(item.get("timestamp", int(stamp.get("sec", 0)) * 1000000000 + int(stamp.get("nanosec", 0))))
        # JSON/JavaScript numbers lose sub-microsecond precision at epoch ns.
        if raw.get("header_timestamp_ns") is None or abs(int(raw["header_timestamp_ns"]) - actual_ns) > 512:
            raise ValueError("clicked_depth_frame_not_retained; reselect_a_retained_frame")
        if raw.get("bag_timestamp_ns") is not None and item.get("log_time") is not None and abs(int(raw["bag_timestamp_ns"]) - int(item["log_time"])) > 512:
            raise ValueError("clicked_depth_log_timestamp_mismatch")
        depth = decode_depth(item)
        if raw.get("image_width") != depth.shape[1] or raw.get("image_height") != depth.shape[0]:
            raise ValueError("native_depth_dimensions_disagree_with_annotation")
        if raw.get("frame_id") and raw["frame_id"] != header.get("frame_id"):
            raise ValueError("depth_annotation_frame_id_mismatch")
        # This calibrated backprojection helper is camera-generic. Its input
        # image and intrinsics are BOTH native depth here, with exact lookup.
        point = world_point_from_rgb_pixel(depth, camera["depth_info"], camera["depth_transform"], x, y, max_radius=0)
        xyz = np.asarray(point["world_xyz_m"])  # T_rgb_depth maps into RGB.
        if not np.isfinite(xyz).all() or xyz[2] <= 0:
            raise ValueError("depth_target_is_behind_rgb_camera")
        width, height, k, d, model = _camera_info(camera["info"])
        if np.any(d):
            cv = _cv2()
            method = cv.fisheye.projectPoints if model == "equidistant" else cv.projectPoints
            uv = method(xyz.reshape(1, 1, 3), np.zeros(3), np.zeros(3), k, d)[0].reshape(2)
        else:
            uv = xyz[:2] / xyz[2] * np.diag(k)[:2] + k[:2, 2]
        if not np.isfinite(uv).all() or not (0 <= round(float(uv[0])) < width and 0 <= round(float(uv[1])) < height):
            raise ValueError("depth_target_projects_outside_rgb")
        projected = copy.deepcopy(annotation)
        projected["qc_annotation"]["pixel_goal"] = {
            **raw, "camera": camera["topic"], "x": float(uv[0]), "y": float(uv[1]),
            "coordinate_space": "rgb_pixels_projected_from_native_depth",
            "timestamp_s": float(rows[index]["timestamp"]) + float(start_seconds)}
        result = apply_rgb(rows, cameras, projected, start_seconds=start_seconds, sample_hz=sample_hz)
        result.update(input_pixel_goal=copy.deepcopy(raw), input_coordinate_space="native_depth_pixels",
                      projection="recorded_depth_intrinsics_and_T_rgb_depth")
        if result.get("status") == "applied":
            pose = rows[index].get("pose." + camera["view"].name)
            if pose is None:
                result.update(world_coordinate_status="not_applied", world_coordinate_reason="camera_pose_unavailable")
            else:
                try:
                    world = world_point_from_rgb_pixel(
                        depth, camera["depth_info"], np.asarray(pose) @ np.asarray(camera["depth_transform"]),
                        x, y, max_radius=0)
                    world.update(depth_source="native_depth_uint16_millimeters",
                                 camera_frame=header.get("frame_id"))
                    result.update(world_coordinate=world, world_coordinate_status="applied")
                except ValueError as exc:
                    result.update(world_coordinate_status="not_applied", world_coordinate_reason=str(exc))
        return result
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        return {**audit, "reason": str(exc)}
