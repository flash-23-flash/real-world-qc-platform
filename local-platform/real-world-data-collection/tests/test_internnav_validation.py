"""Small recorded-media fixtures exercising the full pinned export contract."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from PIL import Image

from internnav_upstream import upstream
import internnav_validation as validation
from internnav_validation import validate_export


class InternNavValidationTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.api = upstream()
        self.view = self.api._CameraView(name="camera_front_optical", height_m=0.8, pitch_deg=0,
            extrinsic=np.array([[0, 0, 1, 0.1], [-1, 0, 0, 0], [0, -1, 0, 0.8], [0, 0, 0, 1]], dtype=np.float32),
            width=4, height=3, fx=4, fy=4, cx=2, cy=1.5, render_rgb=True, render_depth=True)
        self.steps = [dict(timestamp=i*0.2, position_x=i*0.1, position_y=0, position_z=0,
                           rotation_qx=0, rotation_qy=0, rotation_qz=0, rotation_qw=1,
                           linear_velocity=0.5, angular_velocity=0, trajectory_source="recorded_odom")
                      for i in range(3)]
        self.rows = self.api._rows_for_episode(steps=self.steps, episode_index=0, task_index=0,
            global_index_start=0, camera_views=[self.view], goal_metadata={"goal_type": "position",
                "goal_position_x": 0.2, "goal_position_y": 0, "goal_position_z": 0},
            nav_goal_metadata={"nav_goal_position_x": 0.2, "nav_goal_position_y": 0, "nav_goal_position_z": 0,
                "nav_goal_rotation_qx": 0, "nav_goal_rotation_qy": 0, "nav_goal_rotation_qz": 0, "nav_goal_rotation_qw": 1})
        self.readiness = {"training_ready": True, "training_capabilities": ["continuous_control_bc"],
            "training_readiness_scope": "declared_capabilities_only",
            "unsupported_capabilities": ["pixel_goal", "critic", "expert_global_plan"]}
        self.info = self.api._build_info(total_episodes=1, total_frames=3, total_chunks=1,
            total_images=6, fps=5, splits={"train": "0:1"}, camera_views=[self.view],
            rgb_image_views=[self.view], depth_image_views=[self.view])
        self.info["robot_type"] = "x2robot_real"
        self.info["navarena_extensions"].update(self.readiness, missing_fields=["lidar"])
        self.info["navarena_extensions"]["reference_paths"].update(semantics="recorded_trajectory", coordinate_frame="odom")
        self.write_json("meta/info.json", self.info)
        self.write_jsonl("meta/tasks.jsonl", [{"task_index": 0, "task": "move to doorway"}])
        self.write_jsonl("meta/episodes.jsonl", [{"episode_index": 0, "episode_id": "synthetic_segment",
            "task_type": "pointnav", "split": "train", "tasks": ["move to doorway"], "length": 3}])
        self.api._write_camera_metadata(self.root / "meta", [self.view])
        camera = self.read_json("meta/camera_config.json")
        camera["cameras"][0]["extrinsic_source"] = "recorded_tf"
        camera["coordinate_convention"]["base_pose"] = "ROS odom base_link pose"
        self.write_json("meta/camera_config.json", camera)
        self.report = {"export_schema": "internnav-v2.1", **self.readiness, "frame_count": 3,
                       "quality": {"has_image": True}, "decode_error_count": 0, "image_warning_count": 0}
        self.write_json("qc/report.json", self.report)
        self.write_rows()
        self.references = [{"episode_index": 0, "episode_id": "synthetic_segment",
            "reference_path": [[float(step["position_x"]), 0, 0, float(step["timestamp"])] for step in self.steps],
            "reference_path_num_points": 3, "reference_path_length_m": 0.2,
            "reference_path_planner": "none", "reference_path_coordinate_frame": "odom",
            "reference_path_source": "recorded_odom"}]
        self.write_references()
        for index in range(3):
            rgb = self.image_path(index, False)
            depth = self.image_path(index, True)
            rgb.parent.mkdir(parents=True, exist_ok=True)
            depth.parent.mkdir(parents=True, exist_ok=True)
            Image.fromarray(np.full((3, 4, 3), 80, dtype=np.uint8)).save(rgb, "JPEG")
            Image.fromarray(np.full((3, 4), 1200, dtype=np.uint16)).save(depth, "PNG")

    def tearDown(self):
        self.temporary.cleanup()

    def write_json(self, relative, value):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def read_json(self, relative):
        return json.loads((self.root / relative).read_text(encoding="utf-8"))

    def write_jsonl(self, relative, values):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(value) + "\n" for value in values), encoding="utf-8")

    def write_rows(self):
        path = self.root / "data/chunk-000/episode_000000.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(self.rows, schema=self.api._episode_schema([self.view])), path)
        camera = self.read_json("meta/camera_config.json")["cameras"][0]
        stats = self.api._episode_stats(0, self.rows, [] if camera.get("pose_available") is False else [self.view])
        if camera.get("pose_available") is False:
            for field in ("goal." + self.view.name, "relative_goal_frame_id." + self.view.name):
                stats["stats"][field] = self.api._numeric_stats(np.asarray([row[field] for row in self.rows]))
        self.write_jsonl("meta/episodes_stats.jsonl", [stats])

    def mark_unknown(self, *, pose=True, intrinsics=True):
        camera_config = self.read_json("meta/camera_config.json")
        camera = camera_config["cameras"][0]
        camera["depth_alignment"] = "native_unregistered"
        missing = []
        if pose:
            camera.update(pose_available=False, extrinsic=None, extrinsic_source="unresolved_recorded_tf")
            missing.extend(["pose." + self.view.name, "extrinsic." + self.view.name])
            for row in self.rows:
                row["pose." + self.view.name] = [[None] * 4 for _ in range(4)]
        if intrinsics:
            camera.update(intrinsics_available=False, fx=None, fy=None, cx=None, cy=None)
            missing.append("camera_info." + self.view.name)
        self.write_json("meta/camera_config.json", camera_config)
        for metadata in (self.report, self.info["navarena_extensions"]):
            metadata.setdefault("missing_fields", []).extend(missing)
            metadata["unsupported_capabilities"] = [*metadata["unsupported_capabilities"],
                                                    "camera_pose", "calibrated_rgbd_geometry"]
        self.write_json("qc/report.json", self.report)
        self.write_json("meta/info.json", self.info)
        self.write_rows()

    def write_references(self):
        pq.write_table(pa.Table.from_pylist(self.references, schema=self.api._REFERENCE_PATH_SCHEMA),
                       self.root / "meta/reference_paths.parquet")

    def image_path(self, index, depth):
        return self.root / f"videos/chunk-000/observation.images.{'depth' if depth else 'rgb'}.{self.view.name}/episode_000000_{index}.{'png' if depth else 'jpg'}"

    def assert_rejected(self, text=None):
        with self.assertRaisesRegex(ValueError, text or "InternNav validation"):
            validate_export(self.root)

    def test_complete_fixture_passes_and_does_not_mutate_files(self):
        before = {str(path.relative_to(self.root)): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(validate_export(self.root), self.report)
        after = {str(path.relative_to(self.root)): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_unknown_head_calibration_retains_media_with_nested_null_pose_roundtrip(self):
        self.mark_unknown()
        table = pq.read_table(self.root / "data/chunk-000/episode_000000.parquet")
        self.assertTrue(table.schema.equals(self.api._episode_schema([self.view])))
        poses = table.column("pose." + self.view.name).to_pylist()
        self.assertEqual(poses, [[[None] * 4 for _ in range(4)] for _ in range(3)])
        self.assertEqual(validate_export(self.root), self.report)
        self.assertTrue(self.image_path(1, False).is_file())
        self.assertTrue(self.image_path(1, True).is_file())

    def test_unknown_pose_cannot_use_identity_or_zero_values(self):
        self.mark_unknown()
        for fabricated in (np.eye(4).tolist(), np.zeros((4, 4)).tolist()):
            self.rows[0]["pose." + self.view.name] = fabricated
            self.write_rows()
            self.assert_rejected("nested nulls")

    def test_unknown_pose_requires_missing_declarations_in_report_and_info(self):
        self.mark_unknown()
        self.report["missing_fields"].remove("pose." + self.view.name)
        self.write_json("qc/report.json", self.report)
        self.assert_rejected("declare missing")

    def test_unknown_pose_has_no_fabricated_statistics(self):
        self.mark_unknown()
        path = self.root / "meta/episodes_stats.jsonl"
        stats = json.loads(path.read_text(encoding="utf-8"))
        stats["stats"]["pose." + self.view.name] = {"count": [3]}
        self.write_jsonl("meta/episodes_stats.jsonl", [stats])
        self.assert_rejected("fabricated statistics")

    def test_unknown_intrinsics_require_null_not_guess(self):
        self.mark_unknown()
        camera = self.read_json("meta/camera_config.json")
        camera["cameras"][0]["fx"] = 320
        self.write_json("meta/camera_config.json", camera)
        self.assert_rejected("intrinsics must be explicitly null")

    def test_unknown_geometry_cannot_claim_calibrated_capability(self):
        self.mark_unknown()
        self.report["unsupported_capabilities"].remove("calibrated_rgbd_geometry")
        self.write_json("qc/report.json", self.report)
        self.assert_rejected("disable camera-pose")

    def test_unknown_depth_registration_must_be_explicit(self):
        self.mark_unknown()
        camera = self.read_json("meta/camera_config.json")
        camera["cameras"][0].pop("depth_alignment")
        self.write_json("meta/camera_config.json", camera)
        self.assert_rejected("native_unregistered")

    def mark_registered_depth(self):
        config = self.read_json("meta/camera_config.json")
        camera = config["cameras"][0]
        def info(frame):
            return {"width": 4, "height": 3, "k": [4, 0, 2, 0, 4, 1.5, 0, 0, 1],
                    "d": [0, 0, 0, 0, 0], "r": np.eye(3).reshape(-1).tolist(),
                    "p": [4, 0, 2, 0, 0, 4, 1.5, 0, 0, 0, 1, 0],
                    "distortion_model": "plumb_bob", "frame_id": frame}
        camera.update(depth_alignment="registered_to_rgb", T_rgb_depth=np.eye(4).tolist(),
                      camera_info=info("rgb_optical"), depth_camera_info=info("depth_optical"))
        self.write_json("meta/camera_config.json", config)

    def mark_dynamic_pose(self, *, static_sidecar=False):
        """Attach a typed per-frame TF audit to the synthetic RGB stream."""
        config = self.read_json("meta/camera_config.json")
        camera = config["cameras"][0]
        extrinsic = np.asarray(camera["extrinsic"], dtype=np.float64)
        base = validation._base_poses(np.asarray([
            [step[key] for key in ("position_x", "position_y", "position_z",
                                   "rotation_qx", "rotation_qy", "rotation_qz", "rotation_qw",
                                   "linear_velocity", "angular_velocity")]
            for step in self.steps], dtype=np.float64))
        anchor = 1_800_000_000_000_000_000
        camera.update(pose_mode="static_tf" if static_sidecar else "dynamic_tf",
                      per_frame_extrinsics="meta/camera_poses.parquet",
                      tf_path=["odom->base_link", "base_link->" + camera["name"]],
                      tf_policy={"id": "latest_before_rgb_stamp", "max_age_ms": 60})
        if static_sidecar:
            camera["extrinsic_source"] = "recorded_tf"
        else:
            camera["extrinsic"] = None
            camera["extrinsic_source"] = "recorded_dynamic_tf"
        self.write_json("meta/camera_config.json", config)
        provenance = {"path": "meta/camera_poses.parquet", "coordinate_frame": "odom",
                      "timestamp_source": "rgb_header_stamp", "anchor_timestamp_ns": anchor,
                      "sync_tolerance_ms": 60.0}
        self.info["navarena_extensions"]["camera_pose_provenance"] = provenance
        self.write_json("meta/info.json", self.info)
        rows = []
        for index, step in enumerate(self.steps):
            pose = base[index] @ extrinsic
            rows.append({"episode_index": 0, "frame_index": index, "camera": camera["name"],
                         "timestamp_ns": anchor + int(round(step["timestamp"] * 1e9)),
                         "base_pose": base[index].tolist(), "extrinsic": extrinsic.tolist(),
                         "pose": pose.tolist()})
        pq.write_table(pa.Table.from_pylist(rows, schema=validation._pose_sidecar_schema()),
                       self.root / "meta/camera_poses.parquet")

    def test_dynamic_pose_sidecar_passes_and_keeps_camera_extrinsic_null(self):
        self.mark_dynamic_pose()
        camera = self.read_json("meta/camera_config.json")["cameras"][0]
        self.assertIsNone(camera["extrinsic"])
        self.assertEqual(validate_export(self.root), self.report)

    def test_dynamic_pose_sidecar_rejects_pose_mismatch(self):
        self.mark_dynamic_pose()
        table = pq.read_table(self.root / "meta/camera_poses.parquet").to_pylist()
        table[1]["pose"][0][3] += 0.1
        pq.write_table(pa.Table.from_pylist(table, schema=validation._pose_sidecar_schema()),
                       self.root / "meta/camera_poses.parquet")
        self.assert_rejected("sidecar pose disagrees")

    def test_dynamic_pose_sidecar_rejects_timestamp_outside_rgb_tolerance(self):
        self.mark_dynamic_pose()
        table = pq.read_table(self.root / "meta/camera_poses.parquet").to_pylist()
        table[1]["timestamp_ns"] += 61_000_000
        pq.write_table(pa.Table.from_pylist(table, schema=validation._pose_sidecar_schema()),
                       self.root / "meta/camera_poses.parquet")
        self.assert_rejected("timestamp is not synchronized")

    def test_static_pose_sidecar_fallback_passes(self):
        self.mark_dynamic_pose(static_sidecar=True)
        self.assertEqual(validate_export(self.root), self.report)

    def test_dynamic_pose_sidecar_schema_is_strict(self):
        self.mark_dynamic_pose()
        table = pq.read_table(self.root / "meta/camera_poses.parquet")
        table = table.drop(["timestamp_ns"])
        pq.write_table(table, self.root / "meta/camera_poses.parquet")
        self.assert_rejected("sidecar schema")

    def test_unknown_base_pose_allows_independently_calibrated_rgbd_registration(self):
        self.mark_unknown(intrinsics=False)
        self.mark_registered_depth()
        self.assertEqual(validate_export(self.root), self.report)

    def test_registered_depth_without_actual_transform_is_rejected(self):
        self.mark_unknown(intrinsics=False)
        self.mark_registered_depth()
        config = self.read_json("meta/camera_config.json")
        config["cameras"][0]["T_rgb_depth"] = None
        self.write_json("meta/camera_config.json", config)
        self.assert_rejected("T_rgb_depth")

    def test_registered_depth_without_both_camera_info_is_rejected(self):
        self.mark_unknown(intrinsics=False)
        self.mark_registered_depth()
        config = self.read_json("meta/camera_config.json")
        config["cameras"][0]["depth_camera_info"] = None
        self.write_json("meta/camera_config.json", config)
        self.assert_rejected("depth CameraInfo is required")

    def test_registered_depth_must_use_rgb_resolution(self):
        self.mark_unknown(intrinsics=False)
        self.mark_registered_depth()
        self.info["features"]["observation.images.depth." + self.view.name]["shape"] = [2, 3, 1]
        self.write_json("meta/info.json", self.info)
        self.assert_rejected("registered depth resolution")

    def test_known_pose_still_strongly_validated_when_intrinsics_are_unknown(self):
        self.mark_unknown(pose=False)
        self.assertEqual(validate_export(self.root), self.report)
        self.rows[1]["pose." + self.view.name][0][3] += 1
        self.write_rows()
        self.assert_rejected("camera poses disagree")

    def test_wrong_parquet_schema_rejected(self):
        path = self.root / "data/chunk-000/episode_000000.parquet"
        table = pq.read_table(path).drop(["lidar"])
        pq.write_table(table, path)
        self.assert_rejected("schema differs")

    def test_wrong_frame_count_rejected(self):
        self.write_jsonl("meta/episodes.jsonl", [{"episode_index": 0, "length": 4}])
        self.assert_rejected("row count")

    def test_nonmonotonic_time_rejected(self):
        self.rows[1]["timestamp"] = self.rows[0]["timestamp"]
        self.write_rows()
        self.assert_rejected("timestamps")

    def test_bad_frame_index_rejected(self):
        self.rows[1]["frame_index"] = 7
        self.write_rows()
        self.assert_rejected("frame indices")

    def test_nonfinite_state_rejected(self):
        self.rows[0]["observation.state"][0] = float("nan")
        self.write_rows()
        self.assert_rejected("nonfinite observation")

    def test_invalid_quaternion_rejected(self):
        self.rows[0]["observation.state"][6] = 0
        self.write_rows()
        self.assert_rejected("quaternion")

    def test_camera_pose_must_match_state_and_calibration(self):
        self.rows[1]["pose." + self.view.name][0][3] += 1
        self.write_rows()
        self.assert_rejected("camera poses")

    def test_extrinsic_must_be_proper_rotation(self):
        camera = self.read_json("meta/camera_config.json")
        camera["cameras"][0]["extrinsic"][0][2] = 2
        self.write_json("meta/camera_config.json", camera)
        self.assert_rejected("proper rotation")

    def test_extrinsic_requires_real_source(self):
        camera = self.read_json("meta/camera_config.json")
        camera["cameras"][0].pop("extrinsic_source")
        self.write_json("meta/camera_config.json", camera)
        self.assert_rejected("provenance")

    def test_missing_middle_image_rejected(self):
        self.image_path(1, False).unlink()
        self.assert_rejected("missing or empty")

    def test_rgb_wrong_resolution_rejected(self):
        Image.fromarray(np.zeros((1, 2, 3), dtype=np.uint8)).save(self.image_path(1, False), "JPEG")
        self.assert_rejected("image size")

    def test_rgb_wrong_encoding_rejected(self):
        Image.fromarray(np.zeros((3, 4, 3), dtype=np.uint8)).save(self.image_path(1, False), "PNG")
        self.assert_rejected("encoding|truncated")

    def test_truncated_jpeg_rejected(self):
        path = self.image_path(1, False)
        path.write_bytes(path.read_bytes()[:-2])
        self.assert_rejected("truncated")

    def test_jpeg_camera_padding_after_eoi_is_valid_and_preserved(self):
        path = self.image_path(1, False)
        original = path.read_bytes()
        for padding in (b"\x00" * 5, b"camera trailer\x00\xff"):
            with self.subTest(padding=padding):
                padded = original + padding
                path.write_bytes(padded)
                self.assertEqual(validate_export(self.root), self.report)
                self.assertEqual(path.read_bytes(), padded)

    def test_jpeg_end_marker_does_not_make_corrupt_payload_valid(self):
        self.image_path(1, False).write_bytes(b"\xff\xd8broken camera payload\xff\xd9")
        self.assert_rejected("corrupt image")

    def test_permissive_image_decoder_setting_is_rejected(self):
        with patch("internnav_validation.ImageFile.LOAD_TRUNCATED_IMAGES", True):
            self.assert_rejected("strict image decoding")

    def test_eight_bit_depth_is_not_accepted_as_millimeters(self):
        Image.fromarray(np.zeros((3, 4), dtype=np.uint8)).save(self.image_path(1, True), "PNG")
        self.assert_rejected("16-bit PNG")

    def test_different_depth_resolution_is_supported_when_declared(self):
        for index in range(3):
            Image.fromarray(np.zeros((2, 3), dtype=np.uint16)).save(self.image_path(index, True), "PNG")
        self.info["features"]["observation.images.depth." + self.view.name]["shape"] = [2, 3, 1]
        self.write_json("meta/info.json", self.info)
        self.assertEqual(validate_export(self.root), self.report)

    def test_image_feature_must_match_camera_views(self):
        self.info["features"]["observation.images.rgb.unknown"] = {"dtype": "image", "shape": [3, 4, 3]}
        self.write_json("meta/info.json", self.info)
        self.assert_rejected("image features")

    def test_training_scope_is_required(self):
        self.report["training_capabilities"] = ["continuous_control_bc", "pixel_goal"]
        self.write_json("qc/report.json", self.report)
        self.assert_rejected("scope readiness")

    def test_lidar_placeholder_requires_missing_declaration(self):
        self.info["navarena_extensions"]["missing_fields"] = []
        self.write_json("meta/info.json", self.info)
        self.assert_rejected("missing lidar")

    def test_pixel_goal_placeholders_are_not_fabricated(self):
        self.rows[0]["goal." + self.view.name] = [100, 120]
        self.write_rows()
        self.assert_rejected("pixel-goal placeholders")

    def test_objectnav_stop_pose_is_not_object_position(self):
        for row in self.rows:
            row.update(goal_type="object", goal_object_category="SnackRack")
        self.write_rows()
        self.assert_rejected("ObjectNav must not")
        for row in self.rows:
            row.update(goal_position_x=None, goal_position_y=None, goal_position_z=None)
        self.write_rows()
        self.assertEqual(validate_export(self.root), self.report)

    def test_recorded_path_cannot_claim_expert_plan(self):
        self.references[0]["reference_path_planner"] = "astar"
        self.write_references()
        self.assert_rejected("expert-plan")

    def test_info_cannot_misdeclare_measured_reference_as_expert(self):
        self.info["navarena_extensions"]["reference_paths"]["semantics"] = "expert_global_plan"
        self.write_json("meta/info.json", self.info)
        self.assert_rejected("not an expert plan")

    def test_recorded_path_must_match_measured_positions(self):
        self.references[0]["reference_path"][1][0] += 1
        self.write_references()
        self.assert_rejected("reference path differs")

    def test_statistics_must_be_present_and_match(self):
        stats = self.api._episode_stats(0, self.rows, [self.view])
        stats["stats"]["action.continuous"]["mean"][0] = 7
        self.write_jsonl("meta/episodes_stats.jsonl", [stats])
        self.assert_rejected("incorrect stats")

    def test_no_template_path_escape(self):
        self.info["image_path"] = "../outside.jpg"
        self.write_json("meta/info.json", self.info)
        self.assert_rejected("safe relative")


if __name__ == "__main__":
    unittest.main()
