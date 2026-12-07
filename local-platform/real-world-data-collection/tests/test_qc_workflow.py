import concurrent.futures
from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
import sqlite3
import tempfile
import unittest

from qc_store import QCStore
from qc_workflow import QCWorkflow, MAGIC, atomic_json
from qc_conversion_worker import run_job, reconcile_documents


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.raw, self.cache = self.root / "raw", self.root / "cache"
        self.raw.mkdir()
        self.cache.mkdir()
        self.session = self.raw / "raw" / "robot" / "2026-10-09" / "run1"
        (self.session / "raw/bag").mkdir(parents=True)
        self.bag = self.session / "raw/bag/test.mcap"
        self.bag.write_bytes(MAGIC + b"unchanged source bytes" + MAGIC)
        (self.session / "episode.json").write_text('{"robot_id":"robot","instruction":"old","started_at":"2026-10-09T01:00:00Z"}', encoding="utf-8")
        self.qc = QCStore(self.root / "qc", self.raw, self.cache)
        self.workflow = QCWorkflow(self.qc, self.root / "episodes")
        self.reference = self.workflow._reference("run1", self.session.relative_to(self.raw).as_posix())
        self.sessions = [{"id": "run1", "duration_s": 10, "status": "ready"}]

    def tearDown(self):
        self.temp.cleanup()

    def approve(self, **segment_changes):
        source = self.workflow._source("run1", self.reference)
        self.qc.save_report("run1", {"mode": "full", "overall_status": "pass", "duration_s": 10,
                    "source_fingerprint": source["fingerprint"], "reviewed_by": "reviewer", "reviewed_at": "2026-10-09",
                    "checks": [{"name": "boundary", "status": "pass"}], "manual_checks": [{"name": "visual", "status": "pass"}]})
        segment = {"id": "nav1", "task_type": "PointNav", "instruction": "go to the doorway",
                   "markers": {"Nav_Start": 1, "Nav_Stop": 3}, "quality": "normal", "status": "approved",
                   "review": {"collision": False, "pause": False, "path_optimal": True}}
        segment.update(segment_changes)
        version = self.qc.document("run1", self.reference)["version"]
        return self.qc.save_document("run1", {"expected_version": version, "operator": "reviewer", "status": "approved", "segments": [segment]}, self.reference)

    def queue(self):
        self.approve()
        return self.workflow.reconcile("run1", self.reference)

    def fake_runner(self, command, **kwargs):
        output = Path(command[command.index("--output") + 1])
        (output / "data/chunk-000").mkdir(parents=True)
        (output / "meta").mkdir()
        (output / "qc").mkdir()
        (output / "videos").mkdir()
        import pyarrow as pa
        import pyarrow.parquet as pq
        pq.write_table(pa.table({"frame_index": list(range(10)), "timestamp": [x / 5 for x in range(10)],
                                "observation.images": ["{}"] * 10}), output / "data/chunk-000/episode_000000.parquet")
        for name in ("episode.json", "camera_config.json", "episodes.jsonl"):
            (output / "meta" / name).write_text("{}", encoding="utf-8")
        atomic_json(output / "qc/report.json", {"frame_count": 10, "quality": {"has_image": True}, "missing_fields": ["goal_position", "expert_action"]})
        (output / "videos/image.jpg").write_bytes(b"fake image is only used by mocked worker tests")
        return subprocess.CompletedProcess(command, 0)

    def test_balanced_idempotent_allocation_nine_reviewers(self):
        sessions = [{"id": "run" + str(i), "duration_s": float(i)} for i in range(149)]
        members = [{"id": str(i), "name": "Reviewer " + str(i)} for i in range(9)]
        first = self.workflow.assign(sessions, members)
        counts = sorted(m["assigned"] for m in first["members"])
        self.assertEqual(counts, [16]*4 + [17]*5)
        self.assertEqual(first["assignments"], self.workflow.assign(list(reversed(sessions)), members)["assignments"])
        with self.assertRaises(ValueError):
            self.workflow.assign(sessions, members[:-1])

    def test_missing_human_decisions_never_queues(self):
        status = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(status["status"], "blocked")
        self.assertIsNone(self.workflow.claim("worker"))

    def test_pass_gate_requires_full_report_and_human_review(self):
        self.approve()
        for field, value in (("mode", "sampled"), ("reviewed_by", ""), ("overall_status", "needs_review")):
            saved = self.qc.report("run1")
            changed = dict(saved, **{field: value})
            self.qc.save_report("run1", changed)
            self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "blocked")
            self.qc.save_report("run1", saved)

    def test_gate_rejects_flaws_collision_missing_instruction_and_object_goal(self):
        for changes in ({"quality": "flawed"}, {"review": {"collision": True}}, {"instruction": ""},
                        {"task_type": "ObjectNav", "category": "Chair"}, {"markers": {"Nav_Start": 3, "Nav_Stop": 30}}):
            self.approve(**changes)
            self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "blocked", changes)

    def test_batch_titles_preserve_source_and_update_with_reviewed_task(self):
        workflow = QCWorkflow(self.qc, self.root / "episodes", export_date="20261007")
        row = {"id": "run1", "title": "Go to desk", "started_at": "2026-10-04T11:00:00Z"}
        before = (self.session / "episode.json").read_bytes()
        self.assertEqual(workflow.display_record(row)["title"], "20261004_190000_待标注_Go to desk")
        self.approve()
        titled = workflow.display_record(row)
        self.assertEqual(titled["title"], "20261004_190000_PointNav_Go to desk")
        self.assertEqual(titled["original_title"], "Go to desk")
        self.assertEqual(titled["started_at"], row["started_at"])
        self.assertEqual(workflow.display_record(titled)["title"], titled["title"])
        self.assertEqual(workflow.board([row])["assignments"][0]["title"], titled["title"])
        self.assertEqual(before, (self.session / "episode.json").read_bytes())

    def test_analytics_summarizes_qc_quality_labels_and_date_filter(self):
        version = self.qc.document("run1", self.reference)["version"]
        self.qc.save_document("run1", {"expected_version": version, "operator": "reviewer",
            "status": "draft", "segments": [{"task_type": "ObjectNav", "object_category": "SnackRack",
            "quality": "normal"}]}, self.reference)
        self.qc.save_report("run1", {"mode": "full", "overall_status": "pass",
            "checks": [{"name": "boundary", "status": "pass"}]})
        result = self.workflow.analytics([{"id": "run1", "title": "run1",
            "started_at": "2026-10-09T01:00:00Z", "duration_s": 3600, "size_bytes": 1024}],
            start_date="2026-10-09", end_date="2026-10-09")
        self.assertEqual(result["summary"]["records"], 1)
        self.assertEqual(result["summary"]["hours"], 1.0)
        self.assertEqual(result["summary"]["qc_passed"], 1)
        self.assertEqual(result["task_types"][0], {"label": "ObjectNav", "count": 1})
        self.assertEqual(result["categories"][0]["label"], "SnackRack")
        self.assertEqual(len(result["timeline"]), 1)
        self.assertEqual(result["timeline"][0]["date"], "2026-10-09")
        self.assertEqual(result["timeline"][0]["episode_count"], 1)
        self.assertEqual(result["timeline"][0]["active_s"], 3600.0)
        self.assertEqual(result["timeline"][0]["episodes"][0]["start_at"], "2026-10-09T09:00:00+08:00")
        self.assertEqual(result["records"][0]["start_at"], "2026-10-09T09:00:00+08:00")
        filtered = self.workflow.analytics([{"id": "run1", "started_at": "2026-10-09T01:00:00Z"}],
                                           start_date="2026-10-10")
        self.assertEqual(filtered["summary"]["records"], 0)
        self.assertEqual(filtered["timeline"], [])

    def test_task_grouped_date_changes_job_identity_not_original_timestamps(self):
        self.approve()
        old = self.workflow._payload("run1", self.reference)
        new_workflow = QCWorkflow(self.qc, self.root / "episodes", export_date="20261007")
        new = new_workflow._payload("run1", self.reference)
        self.assertEqual(new["source"], old["source"])
        self.assertEqual(new["segments"], old["segments"])
        self.assertEqual(new["config"]["export_date"], "20261007")
        self.assertEqual(new["config"]["export_layout"], "task-grouped-stable-v2")
        self.assertNotIn("export_date", old["config"])
        with self.assertRaises(ValueError):
            QCWorkflow(self.qc, self.root / "episodes", export_date="20260230")

    def test_gate_rejects_nonfinite_and_empty_annotation(self):
        self.approve()
        document = self.qc.document("run1", self.reference)["document"]
        document["segments"][0]["markers"]["Nav_Stop"] = float("nan")
        with closing(self.qc._connect()) as con, con:
            con.execute("UPDATE documents SET body_json=? WHERE session_id='run1'", (json.dumps(document),))
        self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "blocked")

    def test_other_task_types_are_preserved_but_cannot_export(self):
        for task in ("PersonFollowing", "InstructionFollow"):
            self.approve(task_type=task, person={"target_id": "p1", "upper_clothing": "red", "lower_clothing": "black"})
            before = self.qc.document("run1", self.reference)["document"]
            result = self.workflow.reconcile("run1", self.reference)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("Only PointNav and ObjectNav", result["reason"])
            self.assertEqual(before, self.qc.document("run1", self.reference)["document"])
            self.assertIsNone(self.workflow.claim("worker"))
            grouped = QCWorkflow(self.qc, self.root / "episodes", export_date="20261007")
            self.assertIn(task, grouped.display_record({"id": "run1", "title": "Legacy task"})["title"])

    def test_deduplicates_http_and_daemon_references(self):
        self.queue()
        enriched = dict(self.reference, original_instruction="old", duration_s=10, episode_id="run1")
        one = self.workflow.reconcile("run1", enriched)
        two = reconcile_documents(self.workflow)[0]
        self.assertEqual(one["job_id"], two["job_id"])
        with closing(self.workflow._connect()) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 1)

    def test_concurrent_claim_single_worker(self):
        self.queue()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            jobs = list(pool.map(lambda i: self.workflow.claim(str(i)), range(8)))
        self.assertEqual(sum(job is not None for job in jobs), 1)

    def test_queued_or_running_scan_invalidates_queued_export(self):
        initial = self.queue()
        scan_path = self.qc.root / "scan_jobs.sqlite3"
        with closing(sqlite3.connect(scan_path)) as con, con:
            con.execute("CREATE TABLE scans(session_id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            con.execute("INSERT INTO scans VALUES ('run1',?)", (json.dumps({"status": "queued"}),))
        state = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(state["status"], "blocked")
        self.assertIn("rescan", state["reason"])
        self.assertIsNone(self.workflow.claim("worker"))
        with closing(self.workflow._connect()) as con:
            self.assertEqual(con.execute("SELECT status FROM jobs WHERE id=?", (initial["job_id"],)).fetchone()[0], "stale")
        with closing(sqlite3.connect(scan_path)) as con, con:
            con.execute("UPDATE scans SET body=?", (json.dumps({"status": "running"}),))
        self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "blocked")

    def test_unknown_scan_queue_schema_fails_closed(self):
        self.queue()
        scan_path = self.qc.root / "scan_jobs.sqlite3"
        with closing(sqlite3.connect(scan_path)) as con, con:
            con.execute("CREATE TABLE incompatible_schema(id TEXT)")
        state = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(state["status"], "blocked")
        self.assertIn("cannot be verified", state["reason"])

    def test_revision_invalidates_ready_export_and_requeues(self):
        initial = self.queue()
        job = self.workflow.claim("worker")
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        ready = json.loads((self.workflow.output_root / "ready.json").read_text(encoding="utf-8"))
        self.assertEqual(len(ready["recordings"]), 1)
        self.assertFalse(ready["training_ready"])
        self.approve(instruction="a revised instruction")
        updated = self.workflow.reconcile("run1", self.reference)
        self.assertNotEqual(initial["job_id"], updated["job_id"])
        self.assertEqual(updated["status"], "queued")
        ready = json.loads((self.workflow.output_root / "ready.json").read_text(encoding="utf-8"))
        self.assertEqual(ready["recordings"], [])
        self.assertTrue((self.workflow.output_root / "versions" / initial["job_id"]).is_dir())

    def test_worker_keeps_source_read_only_and_exports_only_marked_segment(self):
        before = hashlib.sha256(self.bag.read_bytes()).hexdigest()
        self.queue()
        seen = []
        def runner(command, **kwargs):
            seen.append(command)
            return self.fake_runner(command, **kwargs)
        self.assertTrue(run_job(self.workflow, self.workflow.claim("worker"), runner))
        command = seen[0]
        self.assertEqual(command[command.index("--start-seconds") + 1], "1.0")
        self.assertEqual(command[command.index("--end-seconds") + 1], "3.0")
        self.assertIn("--all-images", command)
        self.assertIn("--parquet", command)
        self.assertEqual(before, hashlib.sha256(self.bag.read_bytes()).hexdigest())
        result = self.workflow.board(self.sessions)
        self.assertEqual(result["summary"]["converted"], 1)
        self.assertEqual(result["assignments"][0]["document_version"], 1)

    def test_worker_rejects_incomplete_output_and_bounds_retry(self):
        self.queue()
        for index in range(3):
            job = self.workflow.claim("worker")
            self.assertIsNotNone(job)
            self.assertFalse(run_job(self.workflow, job, lambda command, **kw: subprocess.CompletedProcess(command, 1)))
            with closing(self.workflow._connect()) as con, con:
                con.execute("UPDATE jobs SET available_at=0")
        self.assertIsNone(self.workflow.claim("worker"))
        self.assertEqual(self.workflow.board(self.sessions)["assignments"][0]["conversion"]["status"], "failed")

    def test_revocation_during_conversion_does_not_publish(self):
        self.queue()
        def runner(command, **kwargs):
            self.approve(quality="error")
            return self.fake_runner(command, **kwargs)
        self.assertFalse(run_job(self.workflow, self.workflow.claim("worker"), runner))
        self.assertFalse((self.workflow.output_root / "ready.json").exists())
        self.assertEqual(self.workflow.board(self.sessions)["assignments"][0]["conversion"]["status"], "blocked")

    def test_stale_source_and_incomplete_bag_fail_closed(self):
        self.queue()
        self.bag.write_bytes(MAGIC + b"changed incomplete bytes")
        result = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(result["status"], "blocked")
        self.approve()
        self.workflow.reconcile("run1", self.reference)
        self.assertFalse(run_job(self.workflow, self.workflow.claim("worker"), self.fake_runner))

    def test_output_cannot_overlap_raw_or_qc(self):
        for path in (self.raw, self.raw / "out", self.qc.root / "out", self.cache / "out"):
            with self.assertRaises(ValueError):
                QCWorkflow(self.qc, path)

    def test_true_converter_worker_end_to_end_on_closed_mcap_fixture(self):
        from test_mcap_to_episode import _make_integration_session
        session, _ = _make_integration_session(self.raw)
        sid = session.name
        reference = self.workflow._reference(sid, session.relative_to(self.raw).as_posix())
        source = self.workflow._source(sid, reference)
        self.qc.save_report(sid, {"mode": "full", "overall_status": "pass", "duration_s": 0.202,
                    "source_fingerprint": source["fingerprint"], "reviewed_by": "synthetic-fixture-reviewer", "reviewed_at": "2026-10-09",
                    "checks": [{"name": "boundary", "status": "pass"}], "manual_checks": [{"name": "visual", "status": "pass"}]})
        self.qc.save_document(sid, {"expected_version": 0, "operator": "synthetic-fixture-reviewer", "status": "approved",
                    "segments": [{"id": "nav-fixture", "task_type": "PointNav", "instruction": "reviewed fixture navigation",
                                  "markers": {"Nav_Start": 0.1, "Nav_Stop": 0.202}, "quality": "normal", "status": "approved",
                                  "review": {"collision": False, "pause": False, "path_optimal": True}}]}, reference)
        state = self.workflow.reconcile(sid, reference)
        self.assertEqual(state["status"], "queued")
        before = hashlib.sha256((session / "raw/bag/fixture.mcap").read_bytes()).hexdigest()
        self.assertTrue(run_job(self.workflow, self.workflow.claim("integration-worker")))
        ready = json.loads((self.workflow.output_root / "ready.json").read_text(encoding="utf-8"))
        package = Path(ready["recordings"][0]["path"]) / "segment_0000"
        metadata = json.loads((package / "meta/episode.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["instruction"], "reviewed fixture navigation")
        self.assertEqual(metadata["length"], 1)
        self.assertEqual(metadata["source_provenance"]["qc_document_version"], 1)
        self.assertTrue((package / "data/chunk-000/episode_000000.parquet").is_file())
        self.assertEqual(before, hashlib.sha256((session / "raw/bag/fixture.mcap").read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
