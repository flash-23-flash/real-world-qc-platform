"""Schema migration orchestration; numerical validation has its own test suite.

The converter/validator are deliberately mocked here. These fixtures do not
assert that the legacy synthetic Parquet is an actual trainable dataset.
"""
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from internnav_contract import CONVERSION_FILES, EXPORT_SCHEMA, conversion_dependencies, common_training_capabilities
from qc_conversion_worker import run_job, validate_export
from qc_workflow import QCWorkflow, atomic_json
import test_qc_episode_layout as fixtures


class DependencyContractTest(unittest.TestCase):
    def test_all_runtime_sources_are_hashed_and_missing_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in CONVERSION_FILES:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture " + name, encoding="utf-8")
            before = conversion_dependencies(root)
            self.assertEqual(set(before), set(CONVERSION_FILES))
            (root / "internnav_sensor.py").write_text("changed TF/depth handling", encoding="utf-8")
            after = conversion_dependencies(root)
            self.assertNotEqual(before["internnav_sensor.py"], after["internnav_sensor.py"])
            self.assertEqual(before["mcap_to_internnav.py"], after["mcap_to_internnav.py"])
            (root / "vendor/navarena_provenance.json").unlink()
            with self.assertRaisesRegex(ValueError, "missing or unsafe"):
                conversion_dependencies(root)

    def test_capabilities_are_intersection_not_false_union(self):
        self.assertEqual(common_training_capabilities([
            {"training_capabilities": ["continuous_control_bc", "depth"]},
            {"training_capabilities": ["continuous_control_bc"]}]), ["continuous_control_bc"])
        self.assertEqual(common_training_capabilities([]), [])
        with self.assertRaises(ValueError):
            common_training_capabilities([{"training_capabilities": "all_training"}])


class InternNavMigrationTest(unittest.TestCase):
    setUp = fixtures.GroupedWorkerTest.setUp
    tearDown = fixtures.GroupedWorkerTest.tearDown
    approve = fixtures.GroupedWorkerTest.approve
    queue = fixtures.GroupedWorkerTest.queue
    fake_runner = fixtures.GroupedWorkerTest.fake_runner
    ready = fixtures.GroupedWorkerTest.ready

    def initial(self):
        job = self.queue(multiple=True)
        self.assertTrue(run_job(self.workflow, job, self.fake_runner))
        self.old_output = self.ready()[0]
        self.old_markers = {item["path"]: (Path(item["path"]) / "qc_export.json").read_bytes()
                            for item in self.old_output["datasets"]}
        self.document_before = self.qc.document("run1", self.reference)
        self.report_before = self.qc.report("run1")
        return job

    def use_adapter(self):
        self.runtime = self.root / "new-runtime"
        for name in CONVERSION_FILES:
            path = self.runtime / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# mock runtime dependency " + name, encoding="utf-8")
        self.workflow = QCWorkflow(self.qc, self.root / "episodes",
                                   self.runtime / "mcap_to_internnav.py", export_date="20261007")

    def mock_validator(self, output):
        return json.loads((Path(output) / "qc/report.json").read_text(encoding="utf-8"))

    def training_runner(self, command, **kwargs):
        result = self.fake_runner(command, **kwargs)
        output = Path(command[command.index("--output") + 1])
        annotation = json.loads(Path(command[command.index("--annotation-file") + 1]).read_text(encoding="utf-8"))
        path_minimum = (getattr(self, "objectnav_path_minimum", "0.0")
                        if annotation["task_type"] == "ObjectNav" else "1.0")
        atomic_json(output / "qc/report.json", {
            "export_schema": EXPORT_SCHEMA, "frame_count": 10,
            "training_ready": True, "training_capabilities": ["continuous_control_bc"],
            "quality": {"has_image": True, "training_ready": True},
            "missing_fields": ["expert_action", "pixel_goal"]})
        for flag, value in (("--min-duration-s", "5.0"), ("--min-path-length-m", path_minimum),
                            ("--sync-tolerance-ms", "60.0"), ("--max-frames", "0")):
            self.assertEqual(command[command.index(flag) + 1], value)
        return result

    def validator_patch(self, validator=None):
        module = SimpleNamespace(validate_export=validator or self.mock_validator)
        return patch.dict(sys.modules, {"internnav_validation": module})

    def assert_approvals_unchanged(self):
        self.assertEqual(self.qc.document("run1", self.reference), self.document_before)
        self.assertEqual(self.qc.report("run1"), self.report_before)

    def assert_old_bytes_preserved(self):
        for path, value in self.old_markers.items():
            self.assertEqual((Path(path) / "qc_export.json").read_bytes(), value)

    def complete_training_export(self):
        self.initial()
        self.use_adapter()
        self.workflow.reconcile("run1", self.reference)
        job = self.workflow.claim("training-worker")
        with self.validator_patch():
            self.assertTrue(run_job(self.workflow, job, self.training_runner))
        return job

    def test_schema_migration_requeues_then_replaces_same_slots_without_new_approvals(self):
        old_job = self.initial()
        self.use_adapter()
        state = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(state["status"], "queued")
        self.assertNotEqual(state["job_id"], old_job["id"])
        self.assertEqual(self.ready(), [])
        self.assert_old_bytes_preserved()
        self.assert_approvals_unchanged()
        job = self.workflow.claim("schema-migration")
        self.assertEqual(job["payload"]["config"]["export_schema"], EXPORT_SCHEMA)
        self.assertIn("internnav_sensor.py", job["payload"]["converter_dependencies"])
        with self.validator_patch():
            self.assertTrue(run_job(self.workflow, job, self.training_runner))
        result = self.ready()[0]
        self.assertEqual([item["path"] for item in result["datasets"]],
                         [item["path"] for item in self.old_output["datasets"]])
        self.assertEqual(result["export_schema"], EXPORT_SCHEMA)
        self.assertTrue(result["training_ready"])
        self.assertEqual(result["training_capabilities"], ["continuous_control_bc"])
        self.assertEqual(result["training_readiness_scope"], "declared_capabilities_only")
        for item in result["datasets"]:
            self.assertEqual(item["missing_fields"], ["expert_action", "pixel_goal"])
            old_path = Path(item["path"])
            saved = Path(result["previous_output_backup"]) / old_path.relative_to(self.workflow.output_root) / "qc_export.json"
            self.assertEqual(saved.read_bytes(), self.old_markers[str(old_path)])
        with closing(self.workflow._connect()) as con:
            self.assertEqual(con.execute("SELECT status FROM jobs WHERE id=?", (old_job["id"],)).fetchone()[0], "stale")
        self.assert_approvals_unchanged()

    def test_schema_filter_excludes_unreconciled_old_outputs(self):
        self.initial()
        self.use_adapter()
        with closing(self.workflow._connect()) as con, con:
            self.workflow._write_ready_index(con)
        self.assertEqual(self.ready(), [])
        self.assert_old_bytes_preserved()
        self.assert_approvals_unchanged()

    def test_failed_training_validation_keeps_old_files_but_not_in_ready(self):
        self.initial()
        self.use_adapter()
        self.workflow.reconcile("run1", self.reference)
        job = self.workflow.claim("schema-migration")
        with self.validator_patch(Mock(side_effect=ValueError("path_length_m below 1.0"))):
            self.assertFalse(run_job(self.workflow, job, self.training_runner))
        self.assertEqual(self.ready(), [])
        self.assert_old_bytes_preserved()
        self.assert_approvals_unchanged()

    def test_dependency_mutation_after_enqueue_invalidates_job_before_running_converter(self):
        self.initial()
        self.use_adapter()
        self.workflow.reconcile("run1", self.reference)
        job = self.workflow.claim("schema-migration")
        (self.runtime / "internnav_sensor.py").write_text("changed sensor handling", encoding="utf-8")
        runner = Mock()
        self.assertFalse(run_job(self.workflow, job, runner))
        runner.assert_not_called()
        self.assert_old_bytes_preserved()
        self.assertEqual(self.ready(), [])

    def test_dependency_mutation_during_conversion_prevents_publication(self):
        self.initial()
        self.use_adapter()
        self.workflow.reconcile("run1", self.reference)
        job = self.workflow.claim("schema-migration")
        def runner(command, **kwargs):
            completed = self.training_runner(command, **kwargs)
            (self.runtime / "vendor/navarena_export_contract.py").write_text("schema changed", encoding="utf-8")
            return completed
        with self.validator_patch():
            self.assertFalse(run_job(self.workflow, job, runner))
        self.assert_old_bytes_preserved()
        self.assertEqual(self.ready(), [])
        self.assert_approvals_unchanged()

    def test_training_readiness_is_not_inferred_from_exit_success(self):
        self.initial()
        self.use_adapter()
        self.workflow.reconcile("run1", self.reference)
        job = self.workflow.claim("schema-migration")
        with self.validator_patch(lambda output: {**self.mock_validator(output), "training_ready": False}):
            self.assertFalse(run_job(self.workflow, job, self.training_runner))
        self.assert_old_bytes_preserved()
        self.assertEqual(self.ready(), [])

    def test_compatible_dependency_upgrade_preserves_successful_training_export(self):
        job = self.complete_training_export()
        ready_before = (self.workflow.output_root / "ready.json").read_bytes()
        marker_before = {item["path"]: (Path(item["path"]) / "qc_export.json").read_bytes()
                         for item in self.ready()[0]["datasets"]}
        with closing(self.workflow._connect()) as con:
            payload_before = con.execute("SELECT payload_json FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
        (self.runtime / "internnav_sensor.py").write_text("compatible sensor refactor", encoding="utf-8")
        (self.runtime / "mcap_to_internnav.py").write_text("compatible adapter logging change", encoding="utf-8")
        for _ in range(2):
            state = self.workflow.reconcile("run1", self.reference)
            self.assertEqual(state["job_id"], job["id"])
            self.assertEqual(state["status"], "succeeded")
        self.assertIsNone(self.workflow.claim("must-not-reconvert"))
        self.assertEqual((self.workflow.output_root / "ready.json").read_bytes(), ready_before)
        for path, content in marker_before.items():
            self.assertEqual((Path(path) / "qc_export.json").read_bytes(), content)
        with closing(self.workflow._connect()) as con:
            self.assertEqual(con.execute("SELECT payload_json FROM jobs WHERE id=?", (job["id"],)).fetchone()[0], payload_before)
        self.assert_approvals_unchanged()

    def test_semantic_contract_revision_queues_even_successful_training_export(self):
        job = self.complete_training_export()
        with patch("qc_workflow.EXPORT_CONTRACT_REVISION", "ex001-recorded-odom-rgbd-2"):
            state = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(state["status"], "queued")
        self.assertNotEqual(state["job_id"], job["id"])
        self.assertEqual(self.ready(), [])
        with closing(self.workflow._connect()) as con:
            self.assertEqual(con.execute("SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()[0], "stale")
        self.assert_approvals_unchanged()

    def test_dependency_upgrade_before_claim_replaces_queued_not_started_job(self):
        self.initial()
        self.use_adapter()
        queued = self.workflow.reconcile("run1", self.reference)
        (self.runtime / "internnav_sensor.py").write_text("compatible but different code bytes", encoding="utf-8")
        current = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(current["status"], "queued")
        self.assertNotEqual(current["job_id"], queued["job_id"])
        job = self.workflow.claim("current-code-worker")
        self.assertEqual(job["id"], current["job_id"])
        self.assert_old_bytes_preserved()
        self.assertEqual(self.ready(), [])

    def previous_path_policy_job(self, *, succeeded=False, queued=False):
        """An unchanged approval bound to the pre-relaxation 1 m policy."""
        self.approve(task_type="ObjectNav", category="Chair", category_id=7,
                     object_visible=True, object_reachable=True)
        self.document_before = self.qc.document("run1", self.reference)
        self.report_before = self.qc.report("run1")
        self.use_adapter()
        current_payload = self.workflow._payload
        def old_payload(*args, **kwargs):
            payload = current_payload(*args, **kwargs)
            payload["config"].pop("objectnav_min_path_length_m", None)
            return payload
        with patch.object(self.workflow, "_payload", side_effect=old_payload):
            state = self.workflow.reconcile("run1", self.reference)
            if queued:
                return state
            job = self.workflow.claim("previous-policy-worker")
            if succeeded:
                with patch.object(self, "objectnav_path_minimum", "1.0", create=True), self.validator_patch():
                    self.assertTrue(run_job(self.workflow, job, self.training_runner))
            else:
                with closing(self.workflow._connect()) as con, con:
                    con.execute("UPDATE jobs SET attempts=3 WHERE id=?", (job["id"],))
                self.workflow.finish(job["id"], job["owner"], error="ObjectNav path 0.575 m below 1 m")
            return job

    def test_objectnav_policy_is_task_specific_and_pointnav_only_payload_is_unchanged(self):
        self.approve(task_type="ObjectNav", category="Chair", category_id=7,
                     object_visible=True, object_reachable=True)
        self.document_before = self.qc.document("run1", self.reference)
        self.report_before = self.qc.report("run1")
        self.use_adapter()
        payload = self.workflow._payload("run1", self.reference)
        self.assertEqual(payload["config"]["min_path_length_m"], 1.0)
        self.assertEqual(payload["config"]["objectnav_min_path_length_m"], 0.0)
        self.assertEqual(payload["config"]["min_duration_s"], 5.0)
        self.assertEqual(payload["config"]["sync_tolerance_ms"], 60.0)
        self.assert_approvals_unchanged()
        self.approve()
        pointnav = self.workflow._payload("run1", self.reference)
        self.assertNotIn("objectnav_min_path_length_m", pointnav["config"])
        self.assertEqual(pointnav["config"]["min_path_length_m"], 1.0)

    def test_short_path_gate_relaxation_keeps_successful_output_and_ready_bytes(self):
        old = self.previous_path_policy_job(succeeded=True)
        ready_before = (self.workflow.output_root / "ready.json").read_bytes()
        with closing(self.workflow._connect()) as con:
            old_payload = con.execute("SELECT payload_json FROM jobs WHERE id=?", (old["id"],)).fetchone()[0]
        for _ in range(2):
            state = self.workflow.reconcile("run1", self.reference)
            self.assertEqual(state["status"], "succeeded")
            self.assertEqual(state["job_id"], old["id"])
        self.assertIsNone(self.workflow.claim("must-not-reconvert"))
        self.assertEqual((self.workflow.output_root / "ready.json").read_bytes(), ready_before)
        with closing(self.workflow._connect()) as con:
            self.assertEqual(con.execute("SELECT payload_json FROM jobs WHERE id=?", (old["id"],)).fetchone()[0], old_payload)
        self.assert_approvals_unchanged()

    def test_gate_relaxation_pins_failure_until_explicit_cas_retry(self):
        old = self.previous_path_policy_job()
        for _ in range(2):
            state = self.workflow.reconcile("run1", self.reference)
            self.assertEqual(state["status"], "failed")
            self.assertEqual(state["job_id"], old["id"])
            self.assertIn("0.575", state["reason"])
        self.assertIsNone(self.workflow.claim("no-unrequested-retry"))
        with self.assertRaises(ValueError):
            self.workflow.reconcile("run1", self.reference, retry_failed_job_id="wrong-job-id")
        self.assertEqual(self.workflow.reconcile("run1", self.reference)["job_id"], old["id"])
        retried = self.workflow.reconcile("run1", self.reference, retry_failed_job_id=old["id"])
        self.assertEqual(retried["status"], "queued")
        self.assertNotEqual(retried["job_id"], old["id"])
        with closing(self.workflow._connect()) as con:
            self.assertEqual(con.execute("SELECT status FROM jobs WHERE id=?", (old["id"],)).fetchone()[0], "stale")
            self.assertEqual(con.execute("SELECT attempts FROM jobs WHERE id=?", (retried["job_id"],)).fetchone()[0], 0)
        with self.assertRaises(ValueError):
            self.workflow.reconcile("run1", self.reference, retry_failed_job_id=old["id"])
        job = self.workflow.claim("explicit-short-path-retry")
        self.assertEqual(job["id"], retried["job_id"])
        with self.validator_patch():
            self.assertTrue(run_job(self.workflow, job, self.training_runner))
        self.assertEqual(len(self.ready()[0]["datasets"]), 1)
        self.assert_approvals_unchanged()

    def test_gate_relaxation_replaces_queued_payload_without_explicit_retry(self):
        old = self.previous_path_policy_job(queued=True)
        new = self.workflow.reconcile("run1", self.reference)
        self.assertEqual(new["status"], "queued")
        self.assertNotEqual(new["job_id"], old["job_id"])
        self.assertEqual(self.workflow.claim("new-policy")["id"], new["job_id"])
        self.assert_approvals_unchanged()

    def test_explicit_retry_does_not_bypass_revoked_approval(self):
        old = self.previous_path_policy_job()
        document = self.qc.document("run1", self.reference)["document"]
        self.qc.save_document("run1", {**document, "status": "draft", "expected_version": document["version"]}, self.reference)
        with self.assertRaises(ValueError):
            self.workflow.reconcile("run1", self.reference, retry_failed_job_id=old["id"])
        self.assertIsNone(self.workflow.claim("must-not-convert-draft"))

if __name__ == "__main__":
    unittest.main()
