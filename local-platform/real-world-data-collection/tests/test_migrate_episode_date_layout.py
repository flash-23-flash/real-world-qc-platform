"""Standalone migration safety tests; no MCAP/ROS dependencies."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import migrate_episode_date_layout as migration


class DateMigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "outputs"
        self.root.mkdir()
        self.raw = self.base / "raw"
        self.session_id = "7F_20261007_165029_a7618912"
        session = self.raw / "robot" / self.session_id
        session.mkdir(parents=True)
        # UTC day differs from the actual China recording day.
        (session / "episode.json").write_text(json.dumps({"started_at": "2026-10-06T23:12:00Z"}))
        self.source = self.root / "PointNav" / "vln_real_robot_pointnav_replay_20261001_robot_s0000_internnav_v2"
        self.source.mkdir(parents=True)
        self.target = self.source.parent / "20261007" / self.source.name
        self.marker = {"layout": "task-grouped-stable-v2", "task_type": "PointNav", "batch_date": "20261001",
                       "session_id": self.session_id, "source_ref": f"robot/{self.session_id}",
                       "job_id": "a" * 64, "segment_index": 0, "raw_read_only": True}
        (self.source / "qc_export.json").write_bytes(migration.encode(self.marker))
        (self.source / "data").mkdir()
        (self.source / "data/episode.parquet").write_bytes(b"unchanged media")
        self.output = {"datasets": [{"path": str(self.source), "batch_date": "20261001"}],
                       "segments": [{"path": str(self.source), "batch_date": "20261001"}]}
        audit = self.root / "_internal/jobs" / ("a" * 64)
        audit.mkdir(parents=True)
        self.manifest = audit / "manifest.json"
        self.manifest.write_bytes(migration.encode(self.output))
        self.ready = self.root / "ready.json"
        self.ready.write_bytes(migration.encode({"recordings": [self.output]}))
        self.db = self.base / "workflow.sqlite3"
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY,payload_json TEXT,output_json TEXT,status TEXT)")
            con.execute("INSERT INTO jobs VALUES (?,?,?,'succeeded')", ("a" * 64, '{"immutable":"original"}', json.dumps(self.output)))

    def plan(self):
        return migration.plan(self.root, self.db, self.raw)

    def test_dry_run_no_mutation_then_apply_and_rollback(self):
        before = self.ready.read_bytes()
        plan = self.plan()
        self.assertEqual(len(plan["moves"]), 1)
        self.assertEqual(plan["moves"][0]["target"], str(self.target))
        self.assertEqual(self.ready.read_bytes(), before)
        self.assertTrue(self.source.exists())
        journal_path = migration.apply(plan)
        self.assertFalse(self.source.exists())
        self.assertEqual((self.target / "data/episode.parquet").read_bytes(), b"unchanged media")
        new_marker = migration.load(self.target / "qc_export.json")
        self.assertEqual(new_marker["batch_date"], "20261001")
        self.assertEqual(new_marker["recording_date"], "20261007")
        self.assertEqual(migration.load(self.manifest)["segments"][0]["path"], str(self.target))
        with closing(sqlite3.connect(self.db)) as con, con:
            payload, output = con.execute("SELECT payload_json,output_json FROM jobs").fetchone()
            self.assertEqual(payload, '{"immutable":"original"}')
            self.assertEqual(json.loads(output)["datasets"][0]["recording_date"], "20261007")
        self.assertEqual(self.plan()["moves"], [])
        migration.restore(migration.load(journal_path), journal_path)
        self.assertTrue(self.source.exists())
        self.assertFalse(self.target.exists())
        self.assertEqual(migration.load(self.source / "qc_export.json"), self.marker)
        self.assertEqual(self.ready.read_bytes(), before)

    def test_existing_target_refuses_without_overwriting(self):
        self.target.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "destination already exists"):
            self.plan()
        self.assertTrue(self.source.exists())

    def test_source_escape_refused(self):
        self.marker["source_ref"] = "../outside"
        (self.source / "qc_export.json").write_bytes(migration.encode(self.marker))
        with self.assertRaisesRegex(ValueError, "relative"):
            self.plan()

    def test_ambiguous_timestamp_uses_valid_source_id(self):
        source = self.raw / self.marker["source_ref"] / "episode.json"
        source.write_text('{"started_at":"2026-10-01T12:00:00"}')
        self.assertEqual(self.plan()["moves"][0]["target"], str(self.target))

    def test_unknown_recording_date_refused(self):
        source = self.raw / self.marker["source_ref"]
        source.rename(source.parent / "unknown")
        self.marker.update(session_id="unknown", source_ref="robot/unknown")
        (self.raw / "robot/unknown/episode.json").write_text("{}")
        (self.source / "qc_export.json").write_bytes(migration.encode(self.marker))
        with self.assertRaisesRegex(ValueError, "cannot determine"):
            self.plan()

    def test_failure_after_move_restores_datasets_and_metadata(self):
        writer = migration.atomic_write
        failed = []
        def fail_once(root, path, data, mode=0o666):
            if Path(path) == self.manifest and not failed:
                failed.append(True)
                raise OSError("simulated failed metadata write")
            return writer(root, path, data, mode)
        with patch.object(migration, "atomic_write", fail_once):
            with self.assertRaisesRegex(OSError, "simulated"):
                migration.apply(self.plan())
        self.assertTrue(self.source.exists())
        self.assertFalse(self.target.exists())
        self.assertEqual(migration.load(self.source / "qc_export.json"), self.marker)
        self.assertEqual(migration.load(self.manifest), self.output)

    def test_symlink_destination_parent_refused(self):
        outside = self.base / "elsewhere"
        outside.mkdir()
        try:
            (self.source.parent / "20261007").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlink privilege unavailable")
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.plan()

    def test_multiple_datasets_all_markers_backed_up_and_restored(self):
        second = self.root / "ObjectNav" / "second_episode"
        second.mkdir(parents=True)
        second_marker = {**self.marker, "task_type": "ObjectNav", "segment_index": 1}
        (second / "qc_export.json").write_bytes(migration.encode(second_marker))
        plan = self.plan()
        self.assertEqual(len(plan["moves"]), 2)
        markers = [item for item in plan["files"] if item.get("original_path")]
        self.assertEqual(len(markers), 2)
        journal_path = migration.apply(plan)
        saved = migration.load(journal_path)
        for item in saved["files"]:
            self.assertTrue(Path(item["backup"]).is_file())
        migration.restore(saved, journal_path)
        self.assertEqual(migration.load(self.source / "qc_export.json"), self.marker)
        self.assertEqual(migration.load(second / "qc_export.json"), second_marker)

    def test_active_job_refused(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE jobs SET status='queued'")
        with self.assertRaisesRegex(ValueError, "running/queued"):
            migration.apply(self.plan())
        self.assertTrue(self.source.exists())

    def test_unfinished_publication_refused(self):
        journal = self.root / "_internal/publications/unrecovered.json"
        journal.parent.mkdir()
        journal.write_text('{"state":"prepared"}')
        with self.assertRaisesRegex(ValueError, "recovered first"):
            migration.apply(self.plan())
        self.assertTrue(self.source.exists())


if __name__ == "__main__":
    unittest.main()
