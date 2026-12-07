"""Stable slot replacement, recoverable backups, and late-revision safety."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

import qc_episode_publication as publication
from qc_conversion_worker import run_job
from qc_episode_layout import dataset_relative_path
from qc_workflow import atomic_json
import test_qc_episode_layout as fixtures


class StablePublicationTest(unittest.TestCase):
    setUp = fixtures.GroupedWorkerTest.setUp
    tearDown = fixtures.GroupedWorkerTest.tearDown
    approve = fixtures.GroupedWorkerTest.approve
    queue = fixtures.GroupedWorkerTest.queue
    fake_runner = fixtures.GroupedWorkerTest.fake_runner
    ready = fixtures.GroupedWorkerTest.ready

    def initial(self, multiple=False):
        job = self.queue(multiple=multiple)
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        return self.ready()[0]

    def update(self, mutate=None):
        saved = self.qc.document("run1", self.reference)
        document = saved["document"]
        document["segments"][0]["instruction"] += " revised"
        if mutate:
            mutate(document)
        self.qc.save_document("run1", {**document, "expected_version": saved["version"]}, self.reference)
        self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "queued")
        return self.workflow.claim("revision-worker")

    def snapshots(self, output):
        return {item["path"]: (Path(item["path"]) / "qc_export.json").read_bytes()
                for item in output["datasets"]}

    def assert_original_slots(self, before):
        for path, content in before.items():
            self.assertEqual((Path(path) / "qc_export.json").read_bytes(), content)
            self.assertTrue((Path(path) / "data/chunk-000/episode_000000.parquet").is_file())

    def test_revision_reuses_exact_paths_and_keeps_replaced_bytes(self):
        first = self.initial(multiple=True)
        before = self.snapshots(first)
        job = self.update()
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        second = self.ready()[0]
        self.assertEqual([x["path"] for x in first["datasets"]], [x["path"] for x in second["datasets"]])
        self.assertEqual(second["job_id"], job["id"])
        backup = Path(second["previous_output_backup"])
        for path, content in before.items():
            target = Path(path)
            self.assertEqual((backup / target.relative_to(self.workflow.output_root) / "qc_export.json").read_bytes(), content)
            self.assertNotEqual((target / "qc_export.json").read_bytes(), content)
        self.assertEqual(len(list((self.workflow.output_root / "PointNav" / self.storage_date).iterdir())), 1)
        self.assertEqual(len(list((self.workflow.output_root / "ObjectNav" / self.storage_date).iterdir())), 1)

    def test_second_segment_rename_failure_rolls_back_every_slot(self):
        first = self.initial(multiple=True)
        before = self.snapshots(first)
        job = self.update()
        rename = Path.rename
        failed = []
        def interrupt(path, destination):
            if path.name == "segment_0001" and Path(destination).parent.parent.name == "ObjectNav" and not failed:
                failed.append(True)
                raise OSError("second task rename failed")
            return rename(path, destination)
        with patch.object(Path, "rename", interrupt):
            self.assertFalse(run_job(self.workflow, job, self.fake_runner))
        self.assert_original_slots(before)
        self.assertEqual(self.ready(), [])
        self.assertTrue(any(path.name == "qc_export.json" for path in
                            (self.workflow.output_root / "_internal/replaced").rglob("failed_new/**/qc_export.json")))
        journals = [json.loads(path.read_text(encoding="utf-8")) for path in
                    (self.workflow.output_root / "_internal/publications").glob("*.json")]
        self.assertIn("rolled_back", {item["state"] for item in journals})

    def test_crash_after_old_backup_recovers_and_retry_finishes(self):
        first = self.initial(multiple=True)
        before = self.snapshots(first)
        job = self.update()
        rename = Path.rename
        crashed = []
        def crash_after_move(path, destination):
            result = rename(path, destination)
            if path.parent.parent.name == "PointNav" and "replaced" in Path(destination).parts and not crashed:
                crashed.append(True)
                raise SystemExit("simulated process termination after backup rename")
            return result
        with patch.object(Path, "rename", crash_after_move):
            with self.assertRaises(SystemExit):
                run_job(self.workflow, job, self.fake_runner)
        publication.recover_publications(self.workflow)
        self.assert_original_slots(before)
        publication.recover_publications(self.workflow)
        self.assert_original_slots(before)
        self.assertEqual(self.ready(), [])
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        self.assertEqual(self.ready()[0]["job_id"], job["id"])

    def test_crash_after_ready_write_before_db_commit_restores_old_slots(self):
        first = self.initial(multiple=True)
        before = self.snapshots(first)
        job = self.update()
        write_ready = self.workflow._write_ready_index
        crashed = []
        def interrupt_after_index(con):
            write_ready(con)
            if not crashed:
                crashed.append(True)
                raise SystemExit("simulated termination before SQLite commit")
        with patch.object(self.workflow, "_write_ready_index", interrupt_after_index):
            with self.assertRaises(SystemExit):
                run_job(self.workflow, job, self.fake_runner)
        publication.recover_publications(self.workflow)
        self.assert_original_slots(before)
        self.assertEqual(self.ready(), [])
        self.assertFalse((self.workflow.output_root / "_internal/jobs" / job["id"]).exists())

    def test_post_commit_journal_failure_never_rolls_back_successful_output(self):
        self.initial(multiple=True)
        job = self.update()
        journal_write = publication.journal_write
        interrupted = []
        def fail_commit_marker(workflow, path, value):
            if value["state"] == "committed" and not interrupted:
                interrupted.append(True)
                raise OSError("journal write failure after DB commit")
            return journal_write(workflow, path, value)
        with patch.object(publication, "journal_write", fail_commit_marker):
            run_job(self.workflow, job, self.fake_runner)
        self.assertTrue(interrupted)
        result = self.ready()[0]
        self.assertEqual(result["job_id"], job["id"])
        for item in result["datasets"]:
            value = json.loads((Path(item["path"]) / "qc_export.json").read_text(encoding="utf-8"))
            self.assertEqual(value["job_id"], job["id"])
        with closing(self.workflow._connect()) as con:
            status = con.execute("SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
        self.assertEqual(status, "succeeded")
        publication.recover_publications(self.workflow)
        self.assertEqual(self.ready()[0]["job_id"], job["id"])

    def test_late_human_revision_refuses_publication_without_touching_old_slots(self):
        first = self.initial()
        before = self.snapshots(first)
        job = self.update()
        lock = publication.publication_lock
        changed = []
        @contextmanager
        def revise_before_lock(workflow):
            if not changed:
                changed.append(True)
                self.approve(instruction="newer human decision")
                self.workflow.reconcile("run1", self.reference)
            with lock(workflow) as con:
                yield con
        with patch.object(publication, "publication_lock", revise_before_lock):
            self.assertFalse(run_job(self.workflow, job, self.fake_runner))
        self.assert_original_slots(before)
        self.assertEqual(self.ready(), [])

    def test_deleted_and_task_switched_segments_retire_only_owned_outputs(self):
        first = self.initial(multiple=True)
        root = self.workflow.output_root
        unrelated = root / "ObjectNav" / "unrelated-recording"
        shutil.copytree(Path(first["datasets"][1]["path"]), unrelated)
        identity = json.loads((unrelated / "qc_export.json").read_text(encoding="utf-8"))
        atomic_json(unrelated / "qc_export.json", {**identity, "session_id": "other-recording"})
        unrelated_before = (unrelated / "qc_export.json").read_bytes()
        def switch(document):
            document["segments"] = document["segments"][:1]
            document["segments"][0].update(task_type="ObjectNav", category="Chair", category_id=7,
                                            object_visible=True, object_reachable=True)
        job = self.update(switch)
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        second = self.ready()[0]
        self.assertEqual(len(second["datasets"]), 1)
        self.assertEqual(second["datasets"][0]["task_type"], "ObjectNav")
        for item in first["datasets"]:
            self.assertFalse(Path(item["path"]).exists())
        self.assertEqual((unrelated / "qc_export.json").read_bytes(), unrelated_before)
        self.assertEqual(len(list((root / "PointNav" / self.storage_date).iterdir())), 0)
        self.assertEqual(len(list((root / "ObjectNav").iterdir())), 2)

    def test_dated_legacy_first_path_is_preserved_and_duplicate_old_versions_are_backed_up(self):
        first = self.initial()
        original = Path(first["datasets"][0]["path"])
        first_legacy = original.with_name(original.name.replace("_internnav_v2", "_1111111111111111_internnav_v2"))
        original.rename(first_legacy)
        marker = json.loads((first_legacy / "qc_export.json").read_text(encoding="utf-8"))
        marker.update(layout="task-grouped-v1", qc_document_version=1)
        atomic_json(first_legacy / "qc_export.json", marker)
        later_legacy = original.with_name(original.name.replace("_internnav_v2", "_2222222222222222_internnav_v2"))
        shutil.copytree(first_legacy, later_legacy)
        atomic_json(later_legacy / "qc_export.json", {**marker, "qc_document_version": 2})
        old_bytes = (first_legacy / "qc_export.json").read_bytes()
        job = self.update()
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        second = self.ready()[0]
        self.assertEqual(second["datasets"][0]["path"], str(first_legacy))
        self.assertFalse(later_legacy.exists())
        backup = Path(second["previous_output_backup"])
        self.assertEqual((backup / "PointNav" / self.storage_date / first_legacy.name / "qc_export.json").read_bytes(), old_bytes)
        self.assertTrue((backup / "PointNav" / self.storage_date / later_legacy.name / "qc_export.json").is_file())
        self.assertEqual(len(list(first_legacy.parent.iterdir())), 1)

    def test_unowned_existing_destination_is_never_overwritten(self):
        job = self.queue()
        target = self.workflow.output_root / dataset_relative_path("PointNav", "20261007", "robot", "run1", 0,
                                                                  job["id"], recording_date=self.storage_date)
        target.mkdir(parents=True)
        (target / "user-owned.txt").write_text("do not touch", encoding="utf-8")
        self.assertFalse(run_job(self.workflow, job, self.fake_runner))
        self.assertEqual((target / "user-owned.txt").read_text(encoding="utf-8"), "do not touch")
        self.assertFalse((target / "qc_export.json").exists())
        self.assertEqual(self.ready(), [])

    def test_flat_and_other_date_slots_are_backed_up_not_reused(self):
        first = self.initial()
        root = self.workflow.output_root
        original = Path(first["datasets"][0]["path"])
        flat = root / "PointNav" / original.name
        original.rename(flat)
        another_date = "20261006" if self.storage_date != "20261006" else "20261005"
        previous = root / "PointNav" / another_date / original.name
        shutil.copytree(flat, previous)
        identity = json.loads((previous / "qc_export.json").read_text(encoding="utf-8"))
        atomic_json(previous / "qc_export.json", {**identity, "recording_date": another_date})
        old = {path: (path / "qc_export.json").read_bytes() for path in (flat, previous)}
        job = self.update()
        self.assertEqual({path for path, _ in publication.owned_datasets(self.workflow, job["payload"])},
                         {flat, previous})
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        second = self.ready()[0]
        self.assertEqual(Path(second["datasets"][0]["path"]), original)
        backup = Path(second["previous_output_backup"])
        for path, content in old.items():
            self.assertFalse(path.exists())
            self.assertEqual((backup / path.relative_to(root) / "qc_export.json").read_bytes(), content)

    def test_date_bucket_symlink_is_never_followed(self):
        job = self.queue()
        root = self.workflow.output_root
        bucket = root / "PointNav" / self.storage_date
        bucket.parent.mkdir(parents=True)
        outside = self.root / "outside-date-bucket"
        outside.mkdir()
        (outside / "user-owned.txt").write_text("external bytes", encoding="utf-8")
        try:
            bucket.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        self.assertEqual(publication.owned_datasets(self.workflow, job["payload"]), [])
        self.assertFalse(run_job(self.workflow, job, self.fake_runner))
        self.assertEqual(list(outside.iterdir()), [outside / "user-owned.txt"])
        self.assertEqual(self.ready(), [])

    def test_owned_scan_ignores_arbitrary_nested_directories(self):
        first = self.initial()
        original = Path(first["datasets"][0]["path"])
        unrelated = self.workflow.output_root / "PointNav" / "user-folder" / original.name
        shutil.copytree(original, unrelated)
        job = self.update()
        self.assertEqual([path for path, _ in publication.owned_datasets(self.workflow, job["payload"])],
                         [original])
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        self.assertTrue((unrelated / "qc_export.json").is_file())

    def test_symlink_destination_is_never_followed(self):
        job = self.queue()
        target = self.workflow.output_root / dataset_relative_path("PointNav", "20261007", "robot", "run1", 0,
                                                                  job["id"], recording_date=self.storage_date)
        target.parent.mkdir(parents=True)
        outside = self.root / "external-data"
        outside.mkdir()
        (outside / "user-owned.txt").write_text("external bytes", encoding="utf-8")
        try:
            target.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        self.assertFalse(run_job(self.workflow, job, self.fake_runner))
        self.assertEqual((outside / "user-owned.txt").read_text(encoding="utf-8"), "external bytes")
        self.assertEqual(self.ready(), [])


if __name__ == "__main__":
    unittest.main()
