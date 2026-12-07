import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import numpy as np
from PIL import Image

import backfill_depth_previews as backfill
from internnav_depth_preview import DepthPreviewWriter


class BackfillDepthPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.root = self.base / "episodes"
        self.package = self.root / "ObjectNav/20261004/sample_internnav_v2"
        self.state = self.base / "state"
        self.package.mkdir(parents=True)
        (self.package / "meta").mkdir()
        (self.package / "qc").mkdir()
        self.camera = "camera_head_front_color_optical_frame"
        feature = "observation.images.depth." + self.camera
        self.png_directory = self.package / "videos/chunk-000" / feature
        self.png_directory.mkdir(parents=True)
        for index in range(3):
            depth = np.array([[0, 500, 0, 1600], [65535, 0, 2500, 0]], dtype=np.uint16)
            depth[0, 1] += index
            Image.fromarray(depth).save(self.png_directory / f"episode_000000_{index}.png")
        self._json(self.package / "qc_export.json", {"job_id": "job-A", "session_id": "rec-A",
                                                       "task_type": "ObjectNav", "raw_read_only": True})
        self._json(self.package / "meta/info.json", {"total_frames": 3, "total_episodes": 1,
                                                      "features": {feature: {"shape": [2, 4, 1]}}})
        self._json(self.package / "meta/camera_config.json", {"cameras": [{"name": self.camera,
                   "render_depth": True, "depth_unit": "millimeters"}]})
        self._json(self.package / "qc/report.json", {"untouched": True})
        self.ready = {"recordings": [{"job_id": "job-A", "session_id": "rec-A", "datasets": [
            {"path": str(self.package), "task_type": "ObjectNav", "frame_count": 3}]}]}
        self._json(self.root / "ready.json", self.ready)
        self.target = backfill._ready_targets(self.root)[0][0]

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def _json(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def _original_hashes(self):
        files = list(self.png_directory.iterdir()) + [self.package / name for name in
                ("qc_export.json", "meta/info.json", "meta/camera_config.json", "qc/report.json")]
        files.append(self.root / "ready.json")
        return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}

    def test_all_frames_generated_and_original_png_metadata_ready_unchanged(self):
        before = self._original_hashes()
        result = backfill.backfill_dataset(self.root, self.target, self.state, apply=True)
        self.assertEqual(result["status"], "generated", result)
        self.assertEqual(result["preview_count"], 3)
        self.assertEqual(result["raw_sha256_verified"], 3)
        self.assertEqual(before, self._original_hashes())
        preview = self.package / "qc/depth_preview"
        manifest = json.loads((preview / "manifest.json").read_text())
        self.assertEqual(manifest["frame_count"], 3)
        self.assertEqual(manifest["cameras"][0]["frame_count"], 3)
        sources = [json.loads(line) for line in (preview / "raw_sources.jsonl").read_text().splitlines()]
        self.assertEqual(len(sources), 3)
        self.assertTrue(all(len(source["sha256"]) == 64 for source in sources))
        with Image.open(preview / ("observation.images.depth." + self.camera) / "episode_000000_0.png") as image:
            self.assertEqual(image.mode, "RGB")
            self.assertGreater(np.asarray(image).max(), 50)
        repeated = backfill.backfill_dataset(self.root, self.target, self.state, apply=True)
        self.assertEqual(repeated["status"], "skip_current_preview")

    def test_dryrun_makes_no_output_or_state(self):
        before = self._original_hashes()
        result = backfill.backfill_dataset(self.root, self.target, self.state)
        self.assertEqual(result["status"], "would_generate", result)
        self.assertFalse((self.package / "qc/depth_preview").exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(before, self._original_hashes())

    def test_windows_stat_and_fstat_ctime_difference_is_normalized(self):
        fields = {"st_dev": 1, "st_ino": 2, "st_size": 3,
                  "st_mtime_ns": 700, "st_birthtime_ns": 500}
        descriptor = SimpleNamespace(**fields, st_ctime_ns=700)
        pathname = SimpleNamespace(**fields, st_ctime_ns=500)
        with mock.patch.object(backfill.os, "name", "nt"):
            self.assertEqual(backfill._signature(descriptor), backfill._signature(pathname))
        with mock.patch.object(backfill.os, "name", "posix"):
            self.assertNotEqual(backfill._signature(descriptor), backfill._signature(pathname))

    def test_ready_path_escape_is_rejected(self):
        self.ready["recordings"][0]["datasets"][0]["path"] = str(self.base / "outside")
        self._json(self.root / "ready.json", self.ready)
        with self.assertRaisesRegex(ValueError, "escapes"):
            backfill._ready_targets(self.root)
        self.ready["recordings"][0]["datasets"][0]["path"] = "ObjectNav/../outside"
        self._json(self.root / "ready.json", self.ready)
        with self.assertRaisesRegex(ValueError, "traversal"):
            backfill._ready_targets(self.root)

    def test_symlink_source_is_rejected(self):
        path = self.png_directory / "episode_000000_0.png"
        source = self.base / "outside.png"
        path.rename(source)
        try:
            path.symlink_to(source)
        except OSError:
            self.skipTest("symbolic link privileges unavailable")
        result = backfill.backfill_dataset(self.root, self.target, self.state, apply=True)
        self.assertEqual(result["status"], "error", result)
        self.assertIn("symbolic", result["reason"])
        self.assertFalse((self.package / "qc/depth_preview").exists())

    def test_job_identity_changed_during_generation_never_commits(self):
        original_finish = DepthPreviewWriter.finish

        def change_identity(writer):
            result = original_finish(writer)
            value = json.loads((self.package / "qc_export.json").read_text())
            value["job_id"] = "job-B"
            self._json(self.package / "qc_export.json", value)
            return result

        with mock.patch.object(DepthPreviewWriter, "finish", change_identity):
            result = backfill.backfill_dataset(self.root, self.target, self.state, apply=True)
        self.assertEqual(result["status"], "skip_changed", result)
        self.assertFalse((self.package / "qc/depth_preview").exists())
        self.assertFalse(list(self.package.parent.glob(".depth_preview-stage-*")))

    def test_directory_replaced_during_generation_never_commits_new_dataset(self):
        original_finish = DepthPreviewWriter.finish
        old = self.package.parent / "old_package"

        def replace_package(writer):
            result = original_finish(writer)
            self.package.rename(old)
            self.package.mkdir()
            (self.package / "meta").mkdir()
            (self.package / "qc").mkdir()
            for relative in ("qc_export.json", "meta/info.json", "meta/camera_config.json"):
                (self.package / relative).write_bytes((old / relative).read_bytes())
            return result

        with mock.patch.object(DepthPreviewWriter, "finish", replace_package):
            result = backfill.backfill_dataset(self.root, self.target, self.state, apply=True)
        self.assertIn(result["status"], ("skip_changed", "skip_missing"), result)
        self.assertFalse((self.package / "qc/depth_preview").exists())
        self.assertFalse((old / "qc/depth_preview").exists())
        self.assertFalse(list(self.package.parent.glob(".depth_preview-stage-*")))

    def test_source_changed_during_generation_never_commits(self):
        original_finish = DepthPreviewWriter.finish

        def change_source(writer):
            result = original_finish(writer)
            Image.fromarray(np.ones((2, 4), dtype=np.uint16) * 42).save(self.png_directory / "episode_000000_0.png")
            return result

        with mock.patch.object(DepthPreviewWriter, "finish", change_source):
            result = backfill.backfill_dataset(self.root, self.target, self.state, apply=True)
        self.assertEqual(result["status"], "skip_changed", result)
        self.assertFalse((self.package / "qc/depth_preview").exists())

    def test_missing_meta_is_explicit_skip(self):
        (self.package / "meta/info.json").unlink()
        result = backfill.backfill_dataset(self.root, self.target, self.state, apply=True)
        self.assertEqual(result["status"], "skip_missing", result)
        self.assertFalse((self.package / "qc/depth_preview").exists())

    def test_old_preview_is_preserved_as_backup(self):
        preview = self.package / "qc/depth_preview"
        preview.mkdir()
        (preview / "old-file.txt").write_text("keep me", encoding="utf-8")
        result = backfill.backfill_dataset(self.root, self.target, self.state, apply=True)
        self.assertEqual(result["status"], "generated", result)
        backup = Path(result["previous_preview_backup"])
        self.assertEqual((backup / "old-file.txt").read_text(), "keep me")
        self.assertTrue((preview / "manifest.json").is_file())

    def test_same_dataset_lock_prevents_concurrent_backfill(self):
        with backfill._dataset_lock(self.state, self.package):
            result = backfill.backfill_dataset(self.root, self.target, self.state, apply=True)
        self.assertEqual(result["status"], "skip_locked", result)
        self.assertFalse((self.package / "qc/depth_preview").exists())


if __name__ == "__main__":
    unittest.main()
