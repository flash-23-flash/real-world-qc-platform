"""A software deployment keeps unchanged approved exports, never stale approvals."""
from contextlib import closing
import json
import unittest
from unittest.mock import patch

from qc_workflow import (CONFIG, QCWorkflow, _same_approval_across_code_upgrade,
                         _only_objectnav_path_gate_relaxed, _only_recording_date_added)
import test_qc_workflow as fixtures


class UpgradeCompatibilityTest(unittest.TestCase):
    tearDown = fixtures.WorkflowTest.tearDown
    approve = fixtures.WorkflowTest.approve

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.converter = self.root / "fixture_converter.py"
        self.converter.write_text("# converter before software upgrade\n", encoding="utf-8")
        self.workflow = QCWorkflow(self.qc, self.root / "episodes", self.converter,
                                   export_date="20261007")

    def complete_previous_export(self):
        self.approve()
        with patch("qc_workflow.EXPORT_LAYOUT", "task-grouped-v1"):
            state = self.workflow.reconcile("run1", self.reference)
        job = self.workflow.claim("fixture-owner")
        output = {"path": str(self.root / "episodes" / "old-job"),
                  "datasets": [{"path": str(self.root / "episodes" / "ObjectNav" / "old-versioned-path")}],
                  "export_layout": "task-grouped-v1", "segment_count": 1}
        self.assertTrue(self.workflow.finish(job["id"], job["owner"], output=output))
        self.original_job_id = state["job_id"]
        self.original_output = output
        self.original_ready = (self.workflow.output_root / "ready.json").read_bytes()
        with closing(self.workflow._connect()) as con:
            self.original_payload = con.execute("SELECT payload_json FROM jobs WHERE id=?",
                                                (self.original_job_id,)).fetchone()[0]
        return job

    def upgrade_converter(self):
        self.converter.write_text("# converter after software upgrade\n", encoding="utf-8")

    def reconcile_upgrade(self):
        with patch("qc_workflow.EXPORT_LAYOUT", "task-grouped-current-v2"):
            return self.workflow.reconcile("run1", self.reference)

    def assert_preserved(self, state):
        self.assertEqual(state["status"], "succeeded")
        self.assertEqual(state["job_id"], self.original_job_id)
        self.assertIsNone(self.workflow.claim("unexpected-worker"))
        self.assertEqual((self.workflow.output_root / "ready.json").read_bytes(), self.original_ready)
        with closing(self.workflow._connect()) as con:
            rows = con.execute("SELECT payload_json,output_json,status FROM jobs").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["payload_json"], self.original_payload)
        self.assertEqual(json.loads(rows[0]["output_json"]), self.original_output)
        self.assertEqual(rows[0]["status"], "succeeded")

    def assert_invalidated(self, state, expected="queued"):
        self.assertEqual(state["status"], expected, state)
        self.assertNotEqual(state["job_id"], self.original_job_id)
        with closing(self.workflow._connect()) as con:
            prior = con.execute("SELECT status FROM jobs WHERE id=?", (self.original_job_id,)).fetchone()
        self.assertEqual(prior[0], "stale")
        ready = json.loads((self.workflow.output_root / "ready.json").read_text(encoding="utf-8"))
        self.assertEqual(ready["recordings"], [])

    def test_converter_only_upgrade_preserves_completed_output_and_payload(self):
        self.complete_previous_export()
        self.upgrade_converter()
        with patch("qc_workflow.EXPORT_LAYOUT", "task-grouped-v1"):
            self.assert_preserved(self.workflow.reconcile("run1", self.reference))

    def test_layout_only_upgrade_preserves_completed_output_and_payload(self):
        self.complete_previous_export()
        self.assert_preserved(self.reconcile_upgrade())

    def test_repeated_converter_and_layout_upgrade_does_not_queue(self):
        self.complete_previous_export()
        self.upgrade_converter()
        for _ in range(3):
            self.assert_preserved(self.reconcile_upgrade())

    def test_document_edit_still_queues_new_revision(self):
        self.complete_previous_export()
        self.upgrade_converter()
        document = self.qc.document("run1", self.reference)["document"]
        document["segments"][0]["instruction"] = "go to the updated destination"
        self.qc.save_document("run1", {**document, "expected_version": document["version"]}, self.reference)
        self.assert_invalidated(self.reconcile_upgrade())

    def test_same_content_new_document_version_is_not_silently_reused(self):
        self.complete_previous_export()
        document = self.qc.document("run1", self.reference)["document"]
        self.qc.save_document("run1", {**document, "expected_version": document["version"]}, self.reference)
        self.assert_invalidated(self.reconcile_upgrade())

    def test_new_report_revision_still_queues(self):
        self.complete_previous_export()
        self.qc.save_report("run1", self.qc.report("run1"))
        self.assert_invalidated(self.reconcile_upgrade())

    def test_changed_source_without_new_scan_removes_ready(self):
        self.complete_previous_export()
        self.bag.write_bytes(self.bag.read_bytes() + b"changed source")
        self.assert_invalidated(self.reconcile_upgrade(), "blocked")

    def test_changed_source_with_fresh_approval_queues_new_revision(self):
        self.complete_previous_export()
        self.bag.write_bytes(self.bag.read_bytes() + b"changed source")
        self.approve()
        self.assert_invalidated(self.reconcile_upgrade())

    def test_draft_document_cannot_keep_completed_export_ready(self):
        self.complete_previous_export()
        document = self.qc.document("run1", self.reference)["document"]
        self.qc.save_document("run1", {**document, "status": "draft",
                                     "expected_version": document["version"]}, self.reference)
        self.assert_invalidated(self.reconcile_upgrade(), "blocked")

    def test_failing_report_cannot_keep_completed_export_ready(self):
        self.complete_previous_export()
        self.qc.save_report("run1", {**self.qc.report("run1"), "overall_status": "fail"})
        self.assert_invalidated(self.reconcile_upgrade(), "blocked")

    def test_rescan_blocks_compatibility_reuse(self):
        import sqlite3
        self.complete_previous_export()
        with closing(sqlite3.connect(self.qc.root / "scan_jobs.sqlite3")) as con, con:
            con.execute("CREATE TABLE scans(session_id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            con.execute("INSERT INTO scans VALUES ('run1',?)", (json.dumps({"status": "queued"}),))
        self.assert_invalidated(self.reconcile_upgrade(), "blocked")

    def test_non_layout_config_change_queues(self):
        self.complete_previous_export()
        with patch.dict(CONFIG, {"sample_hz": 10}):
            self.assert_invalidated(self.reconcile_upgrade())

    def test_export_date_change_is_not_ignored(self):
        self.complete_previous_export()
        self.workflow.export_date = "20261008"
        self.assert_invalidated(self.reconcile_upgrade())

    def test_both_current_and_job_must_be_successful_to_reuse(self):
        self.complete_previous_export()
        for table in ("jobs", "current_jobs"):
            with self.subTest(table=table):
                with closing(self.workflow._connect()) as con, con:
                    con.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (self.original_job_id,))
                    con.execute("UPDATE current_jobs SET status='succeeded',job_id=? WHERE session_id='run1'",
                                (self.original_job_id,))
                    con.execute(f"UPDATE {table} SET status='failed'")
                state = self.reconcile_upgrade()
                self.assertEqual(state["status"], "queued")
                self.assertNotEqual(state["job_id"], self.original_job_id)

    def test_succeeded_job_without_output_is_not_reused(self):
        self.complete_previous_export()
        with closing(self.workflow._connect()) as con, con:
            con.execute("UPDATE jobs SET output_json=NULL WHERE id=?", (self.original_job_id,))
        self.assert_invalidated(self.reconcile_upgrade())

    def test_comparison_does_not_mutate_payload_or_ignore_extra_config(self):
        old = {"source": {"fingerprint": "same"}, "converter_sha256": "old",
               "config": {"export_layout": "old-layout", "sample_hz": 5}}
        new = {**old, "converter_sha256": "new", "config": {**old["config"], "export_layout": "new-layout"}}
        original = json.dumps(old, sort_keys=True)
        self.assertTrue(_same_approval_across_code_upgrade(old, new))
        self.assertEqual(json.dumps(old, sort_keys=True), original)
        self.assertFalse(_same_approval_across_code_upgrade(old, {**new, "config": {**new["config"], "unknown": True}}))
        for malformed in (None, [], "bad", {"config": []}):
            self.assertFalse(_same_approval_across_code_upgrade(malformed, new))

    def test_objectnav_gate_compatibility_is_directional_and_exact(self):
        old = {"source": {"fingerprint": "same"}, "converter_sha256": "converter",
               "document": {"version": 2}, "report": {"updated_at": "same"},
               "segments": [{"task_type": "ObjectNav"}],
               "config": {"min_path_length_m": 1.0, "min_duration_s": 5.0,
                          "sync_tolerance_ms": 60.0, "sample_hz": 5}}
        new = {**old, "config": {**old["config"], "objectnav_min_path_length_m": 0.0}}
        originals = json.dumps([old, new], sort_keys=True)
        self.assertTrue(_only_objectnav_path_gate_relaxed(old, new))
        self.assertTrue(_same_approval_across_code_upgrade(old, new))
        self.assertFalse(_only_objectnav_path_gate_relaxed(new, old))
        self.assertFalse(_same_approval_across_code_upgrade(new, old))
        self.assertFalse(_only_objectnav_path_gate_relaxed(old, old))
        for field, value in (("min_path_length_m", 0.0), ("min_duration_s", 0.0),
                             ("sync_tolerance_ms", 100.0), ("sample_hz", 10),
                             ("objectnav_min_path_length_m", False),
                             ("objectnav_min_path_length_m", -1.0),
                             ("objectnav_min_path_length_m", "0.0")):
            with self.subTest(field=field, value=value):
                changed = {**new, "config": {**new["config"], field: value}}
                self.assertFalse(_only_objectnav_path_gate_relaxed(old, changed))
                self.assertFalse(_same_approval_across_code_upgrade(old, changed))
        for field, value in (("document", {"version": 3}), ("report", {"updated_at": "changed"}),
                             ("source", {"fingerprint": "changed"})):
            changed = {**new, field: value}
            self.assertFalse(_only_objectnav_path_gate_relaxed(old, changed))
            self.assertFalse(_same_approval_across_code_upgrade(old, changed))
        # The gate-only comparator excludes code; the broader approval
        # comparator also permits code upgrades, but never changed inputs.
        code_changed = {**new, "converter_sha256": "new-converter"}
        self.assertFalse(_only_objectnav_path_gate_relaxed(old, code_changed))
        self.assertTrue(_same_approval_across_code_upgrade(old, code_changed))
        self.assertEqual(json.dumps([old, new], sort_keys=True), originals)
        for malformed in (None, [], "bad", {"config": []}):
            self.assertFalse(_only_objectnav_path_gate_relaxed(malformed, new))
            self.assertFalse(_only_objectnav_path_gate_relaxed(old, malformed))

    def test_added_recording_day_is_storage_only_but_changed_day_is_not_ignored(self):
        old = {"source": {"fingerprint": "same"}, "document": {"version": 2},
               "config": {"export_date": "20261007", "sample_hz": 5}}
        new = {**old, "config": {**old["config"], "recording_date": "20260922"}}
        self.assertTrue(_only_recording_date_added(old, new))
        self.assertTrue(_same_approval_across_code_upgrade(old, new))
        self.assertFalse(_only_recording_date_added(new, old))
        self.assertFalse(_same_approval_across_code_upgrade(new, old))
        for date in ("", "20260230", "invalid", None, 20261007):
            bad = {**old, "config": {**old["config"], "recording_date": date}}
            self.assertFalse(_same_approval_across_code_upgrade(old, bad))
        changed = {**new, "config": {**new["config"], "recording_date": "20261004"}}
        self.assertFalse(_same_approval_across_code_upgrade(new, changed))
        changed = {**new, "document": {"version": 3}}
        self.assertFalse(_same_approval_across_code_upgrade(old, changed))

    def test_layout_date_upgrade_preserves_existing_failure(self):
        self.approve()
        payload = self.workflow._payload("run1", self.reference)
        old = {**payload, "config": {key: val for key, val in payload["config"].items() if key != "recording_date"}}
        with patch.object(self.workflow, "_payload", return_value=old):
            state = self.workflow.reconcile("run1", self.reference)
            job = self.workflow.claim("test-owner")
            with closing(self.workflow._connect()) as con, con:
                con.execute("UPDATE jobs SET attempts=3 WHERE id=?", (job["id"],))
            self.workflow.finish(job["id"], job["owner"], error="pre-existing TF error")
        after = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(after["job_id"], state["job_id"])
        self.assertEqual(after["status"], "failed")

    def fail_previous_export(self):
        self.approve()
        state = self.workflow.reconcile("run1", self.reference)
        job = self.workflow.claim("failure-fixture")
        with closing(self.workflow._connect()) as con, con:
            con.execute("UPDATE jobs SET attempts=3 WHERE id=?", (job["id"],))
        self.workflow.finish(job["id"], job["owner"], error="original TF failure")
        return state["job_id"]

    def test_code_upgrade_does_not_retry_unrelated_failed_jobs(self):
        previous = self.fail_previous_export()
        with closing(self.workflow._connect()) as con:
            payload = con.execute("SELECT payload_json FROM jobs WHERE id=?", (previous,)).fetchone()[0]
        self.upgrade_converter()
        for _ in range(2):
            state = self.workflow.reconcile("run1", self.reference)
            self.assertEqual((state["job_id"], state["status"], state["reason"]),
                             (previous, "failed", "original TF failure"))
        self.assertIsNone(self.workflow.claim("unexpected-worker"))
        with closing(self.workflow._connect()) as con:
            rows = con.execute("SELECT payload_json,attempts,error FROM jobs").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(tuple(rows[0]), (payload, 3, "original TF failure"))

    def test_explicit_code_upgrade_retry_keeps_failure_history(self):
        previous = self.fail_previous_export()
        self.upgrade_converter()
        with self.assertRaisesRegex(ValueError, "retry conflicts"):
            self.workflow.reconcile("run1", self.reference, retry_failed_job_id="wrong-job")
        state = self.workflow.reconcile("run1", self.reference, retry_failed_job_id=previous)
        self.assertEqual(state["status"], "queued")
        self.assertNotEqual(state["job_id"], previous)
        with closing(self.workflow._connect()) as con:
            history = con.execute("SELECT status,attempts,error FROM jobs WHERE id=?", (previous,)).fetchone()
        self.assertEqual(tuple(history), ("stale", 3, "original TF failure"))

    def test_failed_code_upgrade_does_not_pin_changed_human_revision(self):
        previous = self.fail_previous_export()
        self.upgrade_converter()
        document = self.qc.document("run1", self.reference)["document"]
        document["segments"][0]["instruction"] = "a newly reviewed destination"
        self.qc.save_document("run1", {**document, "expected_version": document["version"]}, self.reference)
        state = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(state["status"], "queued")
        self.assertNotEqual(state["job_id"], previous)

    def test_failed_code_upgrade_cannot_retry_revoked_approval(self):
        previous = self.fail_previous_export()
        self.upgrade_converter()
        document = self.qc.document("run1", self.reference)["document"]
        self.qc.save_document("run1", {**document, "status": "draft", "expected_version": document["version"]}, self.reference)
        with self.assertRaisesRegex(ValueError, "no longer eligible"):
            self.workflow.reconcile("run1", self.reference, retry_failed_job_id=previous)
        self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
