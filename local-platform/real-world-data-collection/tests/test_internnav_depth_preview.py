"""Auxiliary depth previews never change metric training files or arrays."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
from PIL import Image

from internnav_depth_preview import DepthPreviewWriter, depth_statistics, depth_frame_stats


CAMERA = "camera_head_front_color_optical_frame"


class DepthPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def png(self, record):
        with Image.open(self.root / record["preview_image"]) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.mode, "RGB")
            return np.asarray(image).copy()

    def test_original_metric_array_and_training_files_unchanged(self):
        depth = np.array([[0, 200, 1000], [5000, 65535, 2]], dtype=np.uint16)
        original = depth.copy()
        raw = self.root / "videos/chunk-000" / ("observation.images.depth." + CAMERA) / "episode_000000_14.png"
        raw.parent.mkdir(parents=True)
        Image.fromarray(depth).save(raw)
        for name in ("meta/info.json", "qc/report.json", "ready.json"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"keep":"unchanged"}', encoding="utf-8")
        tracked = [path for path in self.root.rglob("*") if path.is_file()]
        hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in tracked}
        writer = DepthPreviewWriter(self.root)
        record = writer.write_frame(CAMERA, 14, depth)
        summary = writer.finish()
        np.testing.assert_array_equal(depth, original)
        with Image.open(raw) as image:
            np.testing.assert_array_equal(np.asarray(image), original)
        self.assertEqual(hashes, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in tracked})
        self.assertTrue(all(path.is_relative_to(self.root / "qc/depth_preview")
                            for path in self.root.rglob("*") if path.is_file() and path not in tracked))
        self.assertTrue(record["preview_only"])
        self.assertTrue(summary["depth_data_unchanged"])
        self.assertEqual(record["raw_image"], raw.relative_to(self.root).as_posix())

    def test_zero_invalid_65535_valid_and_fixed_color_mapping_across_frames(self):
        writer = DepthPreviewWriter(self.root, near_mm=200, far_mm=5000)
        first = writer.write_frame(CAMERA, 0, np.array([[0, 200, 1000, 5000, 65535]], dtype=np.uint16))
        second = writer.write_frame(CAMERA, 1, np.array([[1000, 1, 6000, 0, 0]], dtype=np.uint16))
        a, b = self.png(first), self.png(second)
        np.testing.assert_array_equal(a[0, 0], [0, 0, 0])
        np.testing.assert_array_equal(a[0, 1], [37, 65, 181])
        np.testing.assert_array_equal(a[0, 3], [220, 55, 49])
        np.testing.assert_array_equal(a[0, 4], a[0, 3])
        np.testing.assert_array_equal(a[0, 2], b[0, 0])
        self.assertEqual(first["valid_count"], 4)
        self.assertEqual(first["max_mm"], 65535)
        self.assertEqual(first["min_mm"], 200)
        self.assertFalse(first["empty"])

    def test_sparse_min_positive_thumbnail_reveals_points_and_preserves_extreme(self):
        depth = np.zeros((5, 7), dtype=np.uint16)
        depth[0, 0], depth[1, 1], depth[0, 6], depth[4, 6] = 1000, 2000, 65535, 3000
        original = depth.copy()
        writer = DepthPreviewWriter(self.root, max_width=3)
        record = writer.write_frame(CAMERA, 0, depth)
        preview = self.png(record)
        self.assertEqual(record["pool_block_size"], 3)
        self.assertEqual(preview.shape, (2, 3, 3))
        self.assertEqual(np.count_nonzero(np.any(preview, axis=-1)), 3)
        self.assertEqual(record["valid_count"], 4)
        self.assertEqual(record["total_count"], 35)
        self.assertEqual(record["valid_ratio"], 4 / 35)
        self.assertTrue(preview[0, 2].any(), "65535 must not become an invalid sentinel")
        reference = writer.write_frame("reference", 0, np.array([[1000, 65535, 3000]], dtype=np.uint16))
        colors = self.png(reference)
        np.testing.assert_array_equal(preview[0, 0], colors[0, 0])
        np.testing.assert_array_equal(preview[0, 2], colors[0, 1])
        np.testing.assert_array_equal(preview[1, 2], colors[0, 2])
        np.testing.assert_array_equal(depth, original)

    def test_all_zero_stats_and_summary_remain_finite_json(self):
        writer = DepthPreviewWriter(self.root, max_width=2)
        record = writer.write_frame(CAMERA, 3, np.zeros((3, 5), dtype=np.uint16))
        self.assertTrue(record["empty"])
        self.assertEqual(record["valid_count"], 0)
        self.assertEqual(record["valid_ratio"], 0)
        self.assertTrue(all(record[key] is None for key in ("min_mm", "p50_mm", "p98_mm", "max_mm")))
        self.assertFalse(self.png(record).any())
        summary = writer.finish()
        self.assertEqual(summary["cameras"][0]["empty_frame_count"], 1)
        self.assertIsNone(summary["cameras"][0]["min_mm"])
        self.assertEqual(json.loads((writer.preview_root / "manifest.json").read_text(encoding="utf-8")), summary)
        self.assertNotIn("NaN", (writer.preview_root / "frames.jsonl").read_text())

    def test_sequence_metadata_source_snapshot_and_offline_viewer(self):
        writer = DepthPreviewWriter(self.root)
        source = {"valid_count": 64, "valid_ratio": 1, "note": "</script><img>"}
        writer.write_frame("z_camera", 14, np.array([[1000]], dtype=np.uint16), source_stats=source)
        source["valid_count"] = 0
        returned = writer.write_frame("a_camera", 10, np.array([[0, 2000]], dtype=np.uint16))
        returned["valid_count"] = 999
        writer.write_frame("a_camera", 2, np.array([[1000, 65535]], dtype=np.uint16))
        summary = writer.finish()
        self.assertEqual(summary["frame_count"], 3)
        self.assertEqual(summary["camera_count"], 2)
        frames = [json.loads(line) for line in (writer.preview_root / "frames.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(frame["camera"], frame["frame_index"]) for frame in frames],
                         [("a_camera", 2), ("a_camera", 10), ("z_camera", 14)])
        self.assertEqual(frames[1]["valid_count"], 1)
        self.assertEqual(frames[2]["source_stats"]["valid_count"], 64)
        camera = summary["cameras"][0]
        self.assertEqual((camera["first_frame_index"], camera["last_frame_index"]), (2, 10))
        self.assertEqual(camera["valid_ratio"], 3 / 4)
        html = (writer.preview_root / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("fetch(", html)
        self.assertIn("'../../'+f.rgb_image", html)
        self.assertNotIn("</script><img>", html)
        self.assertIn("\\u003c/script\\u003e", html)
        self.assertIn("固定色阶", html)
        self.assertEqual(summary, writer.finish())
        with self.assertRaises(ValueError):
            writer.write_frame("a_camera", 11, np.ones((1, 1), dtype=np.uint16))

    def test_duplicate_frame_and_preexisting_preview_are_not_overwritten(self):
        writer = DepthPreviewWriter(self.root)
        record = writer.write_frame(CAMERA, 0, np.array([[1000]], dtype=np.uint16))
        path = self.root / record["preview_image"]
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "duplicate"):
            writer.write_frame(CAMERA, 0, np.array([[2000]], dtype=np.uint16))
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(FileExistsError):
            DepthPreviewWriter(self.root)

    def test_validation_rejects_escape_names_bad_pixels_parameters_and_stats(self):
        for changes in ({"near_mm": -1}, {"far_mm": 65536}, {"near_mm": 5000},
                        {"near_mm": float("nan")}, {"max_width": 0}, {"max_width": True}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                DepthPreviewWriter(self.root, **changes)
        writer = DepthPreviewWriter(self.root)
        depth = np.ones((1, 1), dtype=np.uint16)
        for name in ("../escape", "/absolute", "a/b", "a\\b", "C:escape", "", "..", "<script>"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                writer.write_frame(name, 0, depth)
        for index in (-1, True, 1.5, "2"):
            with self.subTest(index=index), self.assertRaises(ValueError):
                writer.write_frame(CAMERA, index, depth)
        for array in (np.ones((2, 2), dtype=np.uint8), np.ones((2, 2), dtype=np.float32),
                      np.zeros((0, 2), dtype=np.uint16), np.zeros((2, 2, 1), dtype=np.uint16)):
            with self.subTest(shape=array.shape), self.assertRaises(ValueError):
                writer.write_frame(CAMERA, 0, array)
        for stats in ([1], {"x": float("nan")}, {"x": object()}):
            with self.subTest(stats=stats), self.assertRaises(ValueError):
                writer.write_frame(CAMERA, 0, depth, source_stats=stats)
        self.assertEqual(list(writer.preview_root.iterdir()), [])

    def test_symlink_escape_is_rejected_where_supported(self):
        other = self.root / "outside"
        other.mkdir()
        qc = self.root / "dataset" / "qc"
        qc.parent.mkdir()
        try:
            qc.symlink_to(other, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation unavailable")
        with self.assertRaises(ValueError):
            DepthPreviewWriter(qc.parent)
        self.assertEqual(list(other.iterdir()), [])

    def test_statistics_and_bigendian_noncontiguous_inputs_preserve_values(self):
        values = np.array([[0, 500, 1000, 2000], [65535, 3000, 4000, 5000]], dtype=">u2")[:, ::2]
        before = values.tobytes()
        stats = depth_statistics(values)
        self.assertEqual(stats["valid_count"], 3)
        self.assertEqual(stats["min_mm"], 1000)
        self.assertEqual(stats["max_mm"], 65535)
        self.assertEqual(stats["p50_mm"], 4000)
        self.assertEqual(depth_frame_stats(values), {
            "pixel_count": 4, "valid_pixel_count": 3, "valid_ratio": 3 / 4,
            "min_valid_mm": 1000, "p50_valid_mm": 4000, "p98_valid_mm": stats["p98_mm"],
            "max_valid_mm": 65535, "empty": False})
        writer = DepthPreviewWriter(self.root, max_width=1)
        record = writer.write_frame(CAMERA, np.int64(7), values)
        self.assertEqual(record["valid_count"], 3)
        self.assertEqual(values.tobytes(), before)

    def test_empty_sequence_viewer_and_manifest_are_available(self):
        writer = DepthPreviewWriter(self.root)
        summary = writer.finish()
        self.assertEqual(summary["frames_file"], "frames.jsonl")
        self.assertEqual(summary["cameras"], [])
        self.assertEqual(summary["frame_count"], 0)
        self.assertEqual((writer.preview_root / "frames.jsonl").read_bytes(), b"")
        self.assertTrue((writer.preview_root / "index.html").is_file())
        self.assertIn("不能用于训练", (writer.preview_root / "index.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
