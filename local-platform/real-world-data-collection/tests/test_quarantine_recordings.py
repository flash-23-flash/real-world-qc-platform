import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import quarantine_recordings as Q


@unittest.skipUnless(os.name == "posix", "production sharing requires POSIX")
class QuarantineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw, self.out, self.qc, self.quarantine = [self.root / name for name in
                                                       ("raw_store", "episodes", "qc", "quarantine")]
        for root in (self.raw, self.out, self.qc):
            root.mkdir()
        self.sid = "probe_20260925_101010_test"
        self.source = self.raw / "raw/robot/2026-09-25" / self.sid
        (self.source / "raw/bag").mkdir(parents=True)
        self.write(self.source / "episode.json", {"started_at": "2026-09-25T02:10:10+00:00"})
        (self.source / "raw/bag/test.mcap").write_bytes(b"unaltered raw bytes")
        with sqlite3.connect(self.qc / "workflow.sqlite3") as c:
            c.executescript("""
                CREATE TABLE current_jobs(session_id TEXT PRIMARY KEY,job_id TEXT,status TEXT,reason TEXT,updated_at TEXT);
                CREATE TABLE assignments(session_id TEXT PRIMARY KEY,member_id TEXT,assigned_at TEXT,actor TEXT);
                CREATE TABLE jobs(id TEXT PRIMARY KEY,session_id TEXT,status TEXT,updated_at TEXT);
            """)
            c.execute("INSERT INTO current_jobs VALUES (?,?,?,?,?)", (self.sid, "job1", "succeeded", "", "before"))
            c.execute("INSERT INTO assignments VALUES (?,?,?,?)", (self.sid, "colleague", "before", "flash"))
            c.execute("INSERT INTO jobs VALUES (?,?,?,?)", ("job1", self.sid, "succeeded", "before"))
        with sqlite3.connect(self.qc / "qc.sqlite3") as c:
            c.executescript("""
                CREATE TABLE documents(session_id TEXT,version INTEGER,body_json TEXT);
                CREATE TABLE reports(session_id TEXT PRIMARY KEY,report_json TEXT);
            """)
            c.execute("INSERT INTO documents VALUES (?,?,?)", (self.sid, 1, '{"status":"draft"}'))
            c.execute("INSERT INTO reports VALUES (?,?)", (self.sid, '{"overall_status":"fail"}'))
        with sqlite3.connect(self.qc / "scan_jobs.sqlite3") as c:
            c.execute("CREATE TABLE scans(session_id TEXT PRIMARY KEY,body TEXT)")
            c.execute("INSERT INTO scans VALUES (?,?)", (self.sid, '{"status":"succeeded"}'))
        self.dataset = self.out / "PointNav/20260925/sample"
        self.dataset.mkdir(parents=True)
        self.write(self.dataset / "qc_export.json", {"session_id": self.sid,
            "source_ref": self.source.relative_to(self.raw).as_posix(), "task_type": "PointNav"})
        (self.dataset / "sample.parquet").write_bytes(b"unchanged export")
        self.ready_row = {"session_id": self.sid, "training_ready": True,
                          "training_capabilities": ["continuous_control_bc"]}
        self.other = {"session_id": "other", "training_ready": True,
                      "training_capabilities": ["continuous_control_bc"]}
        self.write(self.out / "ready.json", {"recordings": [self.ready_row, self.other], "training_ready": True})
        self.decisions = [{"session_id": self.sid, "reason": "probe recording without useful navigation",
                           "evidence": {"review": "explicitly checked probe"}}]

    def write(self, path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def plan(self):
        return Q.plan(self.raw, self.out, self.qc, self.quarantine, self.decisions)

    def test_plan_is_readonly_then_apply_restore_preserves_bytes_and_history(self):
        journal = self.plan()
        self.assertFalse(self.quarantine.exists())
        with Q.stores(self.qc) as cons:
            before = Q.snapshot(cons, self.sid)
        path = Q.apply(journal)
        self.assertFalse(self.source.exists())
        self.assertFalse(self.dataset.exists())
        self.assertEqual(Q.read(self.out / "ready.json")["recordings"], [self.other])
        with Q.stores(self.qc) as cons:
            after = Q.snapshot(cons, self.sid)
        for key in ("documents", "reports", "assignments", "scans"):
            self.assertEqual(before[key], after[key])
        self.assertEqual(after["current_jobs"][0]["status"], "blocked")
        self.assertEqual(after["jobs"][0]["status"], "stale")
        # Other newly published recordings must survive restoring this batch.
        extra = {"session_id": "new", "training_ready": True, "training_capabilities": ["continuous_control_bc"]}
        value = Q.read(self.out / "ready.json")
        value["recordings"].append(extra)
        self.write(self.out / "ready.json", value)
        Q.restore(path)
        self.assertEqual((self.source / "raw/bag/test.mcap").read_bytes(), b"unaltered raw bytes")
        self.assertEqual((self.dataset / "sample.parquet").read_bytes(), b"unchanged export")
        with Q.stores(self.qc) as cons:
            self.assertEqual(before, Q.snapshot(cons, self.sid))
        self.assertEqual({x["session_id"] for x in Q.read(self.out / "ready.json")["recordings"]},
                         {self.sid, "other", "new"})

    def test_requires_specific_evidence_and_real_recording_date(self):
        self.decisions[0]["evidence"] = None
        with self.assertRaisesRegex(ValueError, "evidence"):
            self.plan()
        self.decisions[0]["evidence"] = "record inspected"
        self.write(self.source / "episode.json", {"started_at": "2026-09-30T16:10:10Z"})
        with self.assertRaisesRegex(ValueError, "before cutoff"):
            self.plan()

    def test_refuses_source_and_review_changes_after_plan(self):
        journal = self.plan()
        (self.source / "raw/bag/test.mcap").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "recording changed"):
            Q.apply(journal)
        self.assertTrue(self.source.exists())
        journal = self.plan()
        with sqlite3.connect(self.qc / "qc.sqlite3") as c:
            c.execute("UPDATE documents SET body_json='new review'")
        with self.assertRaisesRegex(ValueError, "workflow changed"):
            Q.apply(journal)
        self.assertTrue(self.source.exists())

    def test_active_conversion_scan_and_escape_rejected(self):
        with sqlite3.connect(self.qc / "workflow.sqlite3") as c:
            c.execute("UPDATE jobs SET status='running'")
        with self.assertRaisesRegex(ValueError, "running conversions"):
            self.plan()
        with sqlite3.connect(self.qc / "workflow.sqlite3") as c:
            c.execute("UPDATE jobs SET status='succeeded'")
        with sqlite3.connect(self.qc / "scan_jobs.sqlite3") as c:
            c.execute("UPDATE scans SET body=?", ('{"status":"running"}',))
        with self.assertRaisesRegex(ValueError, "running scan"):
            self.plan()
        with sqlite3.connect(self.qc / "scan_jobs.sqlite3") as c:
            c.execute("UPDATE scans SET body=?", ('{"status":"succeeded"}',))
        journal = self.plan()
        journal["records"][0]["moves"][0]["target"] = str(self.root / "escape")
        with self.assertRaisesRegex(ValueError, "inside"):
            Q.apply(journal)
        self.assertTrue(self.source.exists())

    def test_partial_rename_failure_restores_source_and_database(self):
        journal = self.plan()
        original = Path.rename
        def rename(path, destination):
            if path == self.dataset:
                raise OSError("simulated export rename failure")
            return original(path, destination)
        with patch.object(Path, "rename", rename):
            with self.assertRaisesRegex(OSError, "simulated"):
                Q.apply(journal)
        self.assertTrue(self.source.exists())
        self.assertTrue(self.dataset.exists())
        self.assertEqual(Q.read(self.out / "ready.json")["recordings"], [self.ready_row, self.other])
        with Q.stores(self.qc) as cons:
            self.assertEqual(Q.snapshot(cons, self.sid), journal["records"][0]["snapshot"])

    def test_restore_does_not_overwrite_reimported_source(self):
        path = Q.apply(self.plan())
        self.source.mkdir()
        (self.source / "keep.txt").write_text("new user bytes")
        with self.assertRaisesRegex(ValueError, "occupied"):
            Q.restore(path)
        self.assertEqual((self.source / "keep.txt").read_text(), "new user bytes")

    def test_refuses_metadata_symlink_outside_source(self):
        metadata = self.source / "episode.json"
        destination = self.root / "other_episode.json"
        metadata.rename(destination)
        metadata.symlink_to(destination)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.plan()

    def test_separate_journal_root_avoids_data_project_journal_writes(self):
        journal_root = self.root / "separate_share/journals"
        journal = Q.plan(self.raw, self.out, self.qc, self.quarantine, self.decisions,
                         journal_root=journal_root)
        original = Q.atomic_json
        def guarded_write(path, value, **kwargs):
            if Path(path).is_relative_to(self.quarantine):
                raise OSError("simulated data-project metadata quota")
            return original(path, value, **kwargs)
        with patch.object(Q, "atomic_json", guarded_write):
            path = Q.apply(journal)
            self.assertTrue(path.is_relative_to(journal_root))
            self.assertFalse((Path(journal["batch_root"]) / "journal.json").exists())
            Q.restore(path)
        self.assertTrue(self.source.exists())
        self.assertEqual(Q.read(path)["state"], "restored")

    def test_separate_journal_rejects_overlap_and_restore_from_wrong_location(self):
        with self.assertRaisesRegex(ValueError, "separate"):
            Q.plan(self.raw, self.out, self.qc, self.quarantine, self.decisions,
                   journal_root=self.raw / "journals")
        journal = Q.plan(self.raw, self.out, self.qc, self.quarantine, self.decisions,
                         journal_root=self.root / "journals")
        path = Q.apply(journal)
        wrong = Path(journal["batch_root"]) / "journal.json"
        self.write(wrong, Q.read(path))
        with self.assertRaisesRegex(ValueError, "recorded quarantine"):
            Q.restore(wrong)
        Q.restore(path)


if __name__ == "__main__":
    unittest.main()
