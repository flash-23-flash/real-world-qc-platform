"""Publication orchestration tests; POSIX permission mechanics have separate tests."""
from contextlib import closing
import hashlib
import json
import unittest
from unittest.mock import patch

import test_qc_workflow as workflow_fixtures
from qc_conversion_worker import run_job


class _SharedWorkerView:
    """Opt the worker into sharing while keeping fixture SQLite writes portable."""
    shared_output = True

    def __init__(self, workflow):
        self.workflow = workflow

    def __getattr__(self, name):
        return getattr(self.workflow, name)


class SharedWorkerPublicationTest(unittest.TestCase):
    setUp = workflow_fixtures.WorkflowTest.setUp
    tearDown = workflow_fixtures.WorkflowTest.tearDown
    approve = workflow_fixtures.WorkflowTest.approve
    queue = workflow_fixtures.WorkflowTest.queue
    fake_runner = workflow_fixtures.WorkflowTest.fake_runner

    def prepare_directory(self, root, directory):
        self.assertTrue(directory.is_relative_to(root))
        directory.mkdir(parents=True, exist_ok=True)

    def test_permissions_are_applied_to_complete_package_before_publication(self):
        self.queue()
        job = self.workflow.claim("worker")
        final = self.workflow.output_root / "versions" / job["id"]
        shared_paths = []

        def share(root, package):
            self.assertEqual(root, self.workflow.output_root)
            self.assertEqual(package.parent.name, ".staging")
            self.assertFalse(final.exists())
            self.assertTrue((package / "SUCCESS.json").is_file())
            self.assertTrue((package / "manifest.json").is_file())
            self.assertTrue((package / "qc_snapshot.json").is_file())
            self.assertTrue((package / "segment_0000.log").is_file())
            self.assertTrue((package / "segment_0000/data/chunk-000/episode_000000.parquet").is_file())
            shared_paths.append(package)

        with patch("qc_conversion_worker.prepare_shared_output_directory", side_effect=self.prepare_directory) as prepare, \
                patch("qc_conversion_worker.make_shared_output_tree", side_effect=share):
            self.assertTrue(run_job(_SharedWorkerView(self.workflow), job, self.fake_runner))
        self.assertEqual([call.args[1] for call in prepare.call_args_list],
                         [self.workflow.output_root / ".staging", final.parent])
        self.assertEqual(len(shared_paths), 1)
        self.assertFalse(shared_paths[0].exists())
        self.assertTrue((final / "SUCCESS.json").is_file())
        ready = json.loads((self.workflow.output_root / "ready.json").read_text(encoding="utf-8"))
        self.assertEqual(ready["recordings"][0]["path"], str(final))

    def test_permission_failure_does_not_publish_or_mark_job_successful(self):
        self.queue()
        job = self.workflow.claim("worker")
        with patch("qc_conversion_worker.prepare_shared_output_directory", side_effect=self.prepare_directory), \
                patch("qc_conversion_worker.make_shared_output_tree", side_effect=PermissionError("sharing denied")):
            self.assertFalse(run_job(_SharedWorkerView(self.workflow), job, self.fake_runner))
        self.assertFalse((self.workflow.output_root / "versions" / job["id"]).exists())
        state = self.workflow.board(self.sessions)["assignments"][0]["conversion"]
        self.assertEqual(state["status"], "queued")
        self.assertIn("sharing denied", state["reason"])
        ready = json.loads((self.workflow.output_root / "ready.json").read_text(encoding="utf-8"))
        self.assertEqual(ready["recordings"], [])

    def test_completed_package_retry_shares_existing_package_without_rewriting(self):
        self.queue()
        job = self.workflow.claim("worker")
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        final = self.workflow.output_root / "versions" / job["id"]

        def contents():
            return {path.relative_to(final).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in final.rglob("*") if path.is_file()}

        before = contents()
        # Reproduce recovery after package publication but before queue commit.
        with closing(self.workflow._connect()) as con, con:
            con.execute("UPDATE jobs SET status='running',owner=? WHERE id=?", (job["owner"], job["id"]))
            con.execute("UPDATE current_jobs SET status='running' WHERE job_id=?", (job["id"],))
        with patch("qc_conversion_worker.prepare_shared_output_directory", side_effect=self.prepare_directory), \
                patch("qc_conversion_worker.make_shared_output_tree") as share:
            self.assertTrue(run_job(_SharedWorkerView(self.workflow), job, self.fake_runner))
        shared = [call.args[1] for call in share.call_args_list]
        self.assertEqual(len(shared), 2)
        self.assertEqual(shared[0].parent.name, ".staging")
        self.assertEqual(shared[1], final)
        self.assertEqual(contents(), before)

    def test_revoked_approval_still_blocks_shared_publication(self):
        self.queue()
        job = self.workflow.claim("worker")

        def revoke(command, **kwargs):
            self.approve(quality="error")
            return self.fake_runner(command, **kwargs)

        with patch("qc_conversion_worker.prepare_shared_output_directory", side_effect=self.prepare_directory), \
                patch("qc_conversion_worker.make_shared_output_tree") as share:
            self.assertFalse(run_job(_SharedWorkerView(self.workflow), job, revoke))
        share.assert_not_called()
        self.assertFalse((self.workflow.output_root / "versions" / job["id"]).exists())
        self.assertEqual(self.workflow.board(self.sessions)["assignments"][0]["conversion"]["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
