"""Task-grouped publication: reviewed segments, source provenance, no partial ready jobs."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from qc_conversion_worker import run_job
from qc_episode_layout import dataset_relative_path, validate_export_date
from qc_workflow import QCWorkflow
import test_qc_workflow as fixtures
from test_qc_worker_shared_output import _SharedWorkerView


class LayoutNamesTest(unittest.TestCase):
    def test_batch_date_is_validated(self):
        self.assertEqual(validate_export_date(""), "")
        self.assertEqual(validate_export_date("20261007"), "20261007")
        for invalid in ("2026-10-07", "20260230", "../20261007", None, 20261007):
            with self.assertRaises(ValueError):
                validate_export_date(invalid)

    def test_names_are_task_grouped_unique_and_traversal_free(self):
        def path(task="PointNav", robot="robot", sid="run", index=0, job="a" * 64):
            return dataset_relative_path(task, "20261007", robot, sid, index, job)
        one = path()
        self.assertEqual(one.parts[:2], ("PointNav", "20261007"))
        self.assertTrue(one.name.startswith("vln_real_robot_pointnav_replay_20261007_robot_"))
        self.assertTrue(one.name.endswith("_internnav_v2"))
        self.assertEqual(one, path(job="b" * 64))
        self.assertEqual(len({one, path(index=1), path(sid="run2"), path(task="ObjectNav")}), 4)
        weird = path(robot="../../robot:../x", sid="../../recording")
        self.assertEqual(len(weird.parts), 3)
        self.assertNotIn("..", weird.as_posix())
        for task in ("../PointNav", "Other", "", "PersonFollowing", "InstructionFollow"):
            with self.assertRaises(ValueError):
                path(task=task)

    def test_recording_date_groups_without_rewriting_existing_dataset_name(self):
        old = dataset_relative_path("PointNav", "20261007", "robot", "run", 0, "a" * 64)
        dated = dataset_relative_path("PointNav", "20261007", "robot", "run", 0, "a" * 64,
                                      recording_date="20261004")
        self.assertEqual(dated.parts[:2], ("PointNav", "20261004"))
        self.assertEqual(dated.name, old.name)
        for invalid in ("", "2026-10-04", "20260230", "../20261004"):
            with self.assertRaises(ValueError):
                dataset_relative_path("PointNav", "20261007", "robot", "run", 0, "a" * 64,
                                      recording_date=invalid)


class GroupedWorkerTest(unittest.TestCase):
    tearDown = fixtures.WorkflowTest.tearDown
    approve = fixtures.WorkflowTest.approve
    fake_runner = fixtures.WorkflowTest.fake_runner

    def setUp(self):
        fixtures.WorkflowTest.setUp(self)
        self.workflow = QCWorkflow(self.qc, self.root / "episodes", export_date="20261007")

    def queue(self, multiple=False):
        self.approve()
        if multiple:
            saved = self.qc.document("run1", self.reference)
            doc = saved["document"]
            doc["segments"].append({**doc["segments"][0], "id": "object2", "task_type": "ObjectNav",
                                    "instruction": "go to the chair", "category": "Chair", "category_id": 7,
                                    "object_visible": True, "object_reachable": True,
                                    "markers": {"Nav_Start": 4, "Nav_Stop": 6}})
            self.qc.save_document("run1", {**doc, "expected_version": saved["version"]}, self.reference)
        state = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(state["status"], "queued", state)
        job = self.workflow.claim("group-worker")
        self.storage_date = job["payload"]["config"].get("recording_date") or "20261007"
        return job

    def ready(self):
        return json.loads((self.workflow.output_root / "ready.json").read_text(encoding="utf-8"))["recordings"]

    def reset_running(self, job):
        with closing(self.workflow._connect()) as con, con:
            con.execute("UPDATE jobs SET status='running',owner=? WHERE id=?", (job["owner"], job["id"]))
            con.execute("UPDATE current_jobs SET status='running' WHERE job_id=?", (job["id"],))

    def prepare_directory(self, root, directory):
        self.assertTrue(directory.is_relative_to(root))
        directory.mkdir(parents=True, exist_ok=True)

    def test_each_task_has_a_self_contained_dataset_and_source_is_unchanged(self):
        before_bag = self.bag.read_bytes()
        before_metadata = (self.session / "episode.json").read_bytes()
        job = self.queue(multiple=True)
        commands = []
        def runner(command, **kwargs):
            commands.append(command)
            return self.fake_runner(command, **kwargs)
        self.assertTrue(run_job(self.workflow, job, runner))
        result = self.ready()[0]
        self.assertEqual(result["export_date"], "20261007")
        self.assertEqual(result["segment_count"], 2)
        self.assertEqual(result["frame_count"], 20)
        self.assertEqual(result["segments"], result["datasets"])
        self.assertEqual(Path(result["path"]), self.workflow.output_root / "_internal/jobs" / job["id"])
        for item in result["datasets"]:
            dataset = Path(item["path"])
            self.assertTrue(dataset.is_absolute())
            self.assertEqual(dataset.parent.name, self.storage_date)
            self.assertEqual(dataset.parent.parent.name, item["task_type"])
            for filename in ("data/chunk-000/episode_000000.parquet", "meta/episode.json", "videos/image.jpg"):
                self.assertTrue((dataset / filename).is_file())
            marker = json.loads((dataset / "qc_export.json").read_text(encoding="utf-8"))
            self.assertFalse(marker["batch_date_is_capture_date"])
            self.assertEqual(marker["source_ref"], self.session.relative_to(self.raw).as_posix())
        for command in commands:
            self.assertEqual(command[command.index("--max-frames") + 1], "0")
            self.assertEqual(command[command.index("--sample-hz") + 1], "5")
        self.assertEqual(self.bag.read_bytes(), before_bag)
        self.assertEqual((self.session / "episode.json").read_bytes(), before_metadata)
        self.assertFalse((self.workflow.output_root / "versions").exists())

    def test_second_invalid_segment_does_not_publish_any_dataset(self):
        job = self.queue(multiple=True)
        seen = []
        def runner(command, **kwargs):
            seen.append(command)
            return (self.fake_runner(command, **kwargs) if len(seen) == 1
                    else subprocess.CompletedProcess(command, 1))
        self.assertFalse(run_job(self.workflow, job, runner))
        self.assertEqual(self.ready(), [])
        self.assertFalse((self.workflow.output_root / "PointNav").exists())
        self.assertFalse((self.workflow.output_root / "ObjectNav").exists())

    def test_same_job_retry_reuses_completed_datasets_without_overwriting(self):
        job = self.queue(multiple=True)
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        before = {x["path"]: hashlib.sha256((Path(x["path"]) / "qc_export.json").read_bytes()).hexdigest()
                  for x in self.ready()[0]["datasets"]}
        self.reset_running(job)
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        after = {x["path"]: hashlib.sha256((Path(x["path"]) / "qc_export.json").read_bytes()).hexdigest()
                 for x in self.ready()[0]["datasets"]}
        self.assertEqual(before, after)
        self.assertEqual(len(list((self.workflow.output_root / "PointNav" / self.storage_date).iterdir())), 1)

    def test_interrupted_multi_directory_publish_is_not_ready_and_is_recoverable(self):
        job = self.queue(multiple=True)
        rename = Path.rename
        interrupted = []
        def interrupt(path, destination):
            if Path(destination).parent.parent.name == "ObjectNav" and not interrupted:
                interrupted.append(True)
                raise OSError("simulated interrupted publication")
            return rename(path, destination)
        with patch.object(Path, "rename", interrupt):
            self.assertFalse(run_job(self.workflow, job, self.fake_runner))
        self.assertEqual(self.ready(), [])
        self.assertEqual(len(list((self.workflow.output_root / "PointNav" / self.storage_date).iterdir())), 0)
        self.assertFalse((self.workflow.output_root / "_internal/jobs" / job["id"]).exists())
        with closing(self.workflow._connect()) as con, con:
            con.execute("UPDATE jobs SET available_at=0")
        retry = self.workflow.claim("retry-worker")
        self.assertTrue(run_job(self.workflow, retry, self.fake_runner))
        self.assertEqual(len(self.ready()[0]["datasets"]), 2)

    def test_shared_permissions_apply_before_first_dataset_publication(self):
        job = self.queue(multiple=True)
        shared = []
        def share(root, package):
            self.assertEqual(package.parent.name, ".staging")
            self.assertTrue((package / "SUCCESS.json").is_file())
            self.assertTrue((package / "segment_0001/qc_export.json").is_file())
            self.assertEqual(list((root / "PointNav" / self.storage_date).iterdir()), [])
            shared.append(package)
        with patch("qc_conversion_worker.prepare_shared_output_directory", side_effect=self.prepare_directory), \
                patch("qc_episode_publication.prepare_shared_output_directory", side_effect=self.prepare_directory), \
                patch("qc_episode_publication.journal_write", side_effect=lambda workflow, path, value: path.write_text(json.dumps(value))), \
                patch("qc_episode_publication.make_shared_output_tree", side_effect=share):
            self.assertTrue(run_job(_SharedWorkerView(self.workflow), job, self.fake_runner))
        self.assertEqual(len(shared), 1)
        self.assertEqual(len(self.ready()[0]["datasets"]), 2)

    def test_layout_config_mismatch_fails_closed(self):
        job = self.queue()
        job["payload"]["config"] = {**job["payload"]["config"], "export_date": "20261008"}
        with patch("qc_conversion_worker.validate_export") as validate:
            self.assertFalse(run_job(self.workflow, job, self.fake_runner))
        validate.assert_not_called()
        self.assertEqual(self.ready(), [])

    def test_real_converter_keeps_images_and_capture_timestamps_in_grouped_dataset(self):
        from test_mcap_to_episode import _make_integration_session
        import pyarrow.parquet as pq
        session, _ = _make_integration_session(self.raw)
        episode_path = session / "episode.json"
        metadata = json.loads(episode_path.read_text(encoding="utf-8"))
        metadata["started_at"] = "2023-11-14T22:13:20Z"
        episode_path.write_text(json.dumps(metadata), encoding="utf-8")
        sid = session.name
        reference = self.workflow._reference(sid, session.relative_to(self.raw).as_posix())
        source = self.workflow._source(sid, reference)
        self.qc.save_report(sid, {"mode": "full", "overall_status": "pass", "duration_s": 0.202,
                    "source_fingerprint": source["fingerprint"], "reviewed_by": "synthetic-fixture-reviewer",
                    "reviewed_at": "2026-10-09", "checks": [{"name": "boundary", "status": "pass"}],
                    "manual_checks": [{"name": "visual", "status": "pass"}]})
        self.qc.save_document(sid, {"expected_version": 0, "operator": "synthetic-fixture-reviewer", "status": "approved",
                    "segments": [{"id": "nav-fixture", "task_type": "PointNav", "instruction": "reviewed fixture navigation",
                                  "markers": {"Nav_Start": 0.1, "Nav_Stop": 0.202}, "quality": "normal", "status": "approved",
                                  "review": {"collision": False, "pause": False, "path_optimal": True}}]}, reference)
        self.assertEqual(self.workflow.reconcile(sid, reference)["status"], "queued")
        self.assertTrue(run_job(self.workflow, self.workflow.claim("integration-worker")))
        dataset = Path(self.ready()[0]["datasets"][0]["path"])
        meta = json.loads((dataset / "meta/episode.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["instruction"], "reviewed fixture navigation")
        self.assertEqual(meta["task_type"], "PointNav")
        self.assertEqual(meta["length"], 1)
        rows = pq.read_table(dataset / "data/chunk-000/episode_000000.parquet").to_pylist()
        self.assertEqual(rows[0]["timestamp_ns"], 1700000000200000000)
        self.assertTrue(any((dataset / "videos").rglob("*.jpg")))
        self.assertTrue(any((dataset / "videos").rglob("*.png")))


if __name__ == "__main__":
    unittest.main()
