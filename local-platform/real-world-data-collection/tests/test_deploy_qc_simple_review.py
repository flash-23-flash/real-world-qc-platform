"""Deployment safety tests: temporary files and fake PIDs only, never production."""
from contextlib import ExitStack, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import Mock, patch

import deploy_qc_simple_review as deployment


@unittest.skipUnless(os.name == "posix", "Linux deployment helper requires POSIX signals and symlinks")
class DeploymentSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.workspace, self.release = self.root / "workspace", self.root / "release"
        self.runtime = self.workspace / "runtime_patch"
        self.stage = self.workspace / "stage"
        for directory in (self.release, self.runtime, self.stage / "replay_static",
                          self.release / "replay_static"):
            directory.mkdir(parents=True, exist_ok=True)
        for name in deployment.FILES:
            (self.release / name).write_text("# original " + name + "\n", encoding="utf-8")
            try:
                (self.runtime / name).symlink_to(self.release / name)
            except OSError as exc:
                self.skipTest("symlink support required: " + str(exc))
            (self.stage / name).write_text("# replacement " + name + "\n", encoding="utf-8")
        (self.release / "replay_static" / deployment.STATIC_FILE).write_text("old js", encoding="utf-8")
        (self.release / "replay_static/index.html").write_text("<html>original</html>", encoding="utf-8")
        (self.stage / "replay_static" / deployment.STATIC_FILE).write_text("new js", encoding="utf-8")
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in (("WORKSPACE", self.workspace), ("RELEASE", self.release),
                            ("RUNTIME", self.runtime), ("OUTPUT", self.root / "output"),
                            ("DB_ROOT", self.root / "databases")):
            self.stack.enter_context(patch.object(deployment, name, value))
        self.services = {
            name: {"parent": {"pid": 1000 + index, "starttime": f"p{index}", "argv": ["fake-parent"], "state": "S"},
                   "child": {"pid": 2000 + index, "starttime": f"c{index}", "argv": ["fake-child"], "state": "S"}}
            for index, name in enumerate(deployment.SERVICES)
        }
        self.worker_lookups = 0

        def discover(name, missing_ok=False):
            found = copy.deepcopy(self.services[name])
            if name == "worker":
                self.worker_lookups += 1
                if self.worker_lookups > 1:
                    found["child"].update(pid=3001, starttime="restarted-worker")
            return found

        self.discover = self.stack.enter_context(patch.object(deployment, "discover", side_effect=discover))
        self.tasks = self.stack.enter_context(patch.object(deployment, "active_tasks",
                                                          return_value={"conversions": [], "scans": []}))
        self.signals = self.stack.enter_context(patch.object(deployment, "signal_checked", return_value=True))
        self.freeze = self.stack.enter_context(patch.object(deployment, "freeze_checked"))
        self.terminate = self.stack.enter_context(patch.object(deployment, "terminate_idle_process"))
        self.health = self.stack.enter_context(patch.object(deployment, "health"))
        # Final tripwire: no code path in this suite may signal an actual PID.
        self.kill = self.stack.enter_context(patch.object(deployment.os, "kill",
                                                        side_effect=AssertionError("real os.kill is forbidden")))
        self.stack.enter_context(redirect_stdout(io.StringIO()))

    def snapshot(self, root):
        result = {}
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                result[relative] = ("link", str(path.readlink()), path.read_bytes() if path.is_file() else None)
            elif path.is_file():
                result[relative] = ("file", path.read_bytes(), path.stat().st_mode & 0o777)
            else:
                result[relative] = ("directory",)
        return result

    def assert_parents_resumed(self):
        resumed = [call.args[0]["pid"] for call in self.signals.call_args_list
                   if call.args[1] == signal.SIGCONT]
        for service in self.services.values():
            self.assertIn(service["parent"]["pid"], resumed)

    def test_default_dry_run_does_not_write_or_signal(self):
        before = self.snapshot(self.root)
        with patch("sys.argv", ["deploy", "--stage", str(self.stage)]):
            self.assertEqual(deployment.main(), 0)
        self.assertEqual(self.snapshot(self.root), before)
        self.signals.assert_not_called()
        self.freeze.assert_not_called()
        self.terminate.assert_not_called()
        self.kill.assert_not_called()

    def test_running_conversion_or_scan_returns_busy_without_writes_or_signals(self):
        for queue in ("conversions", "scans"):
            with self.subTest(queue=queue):
                before = self.snapshot(self.root)
                self.tasks.return_value = {"conversions": [], "scans": []}
                self.tasks.return_value[queue] = [{"session_id": "fake-session", "status": "running"}]
                with patch("sys.argv", ["deploy", "--stage", str(self.stage), "--apply"]):
                    self.assertEqual(deployment.main(), 3)
                self.assertEqual(self.snapshot(self.root), before)
        self.signals.assert_not_called()
        self.freeze.assert_not_called()
        self.terminate.assert_not_called()

    def test_queued_tasks_are_not_mutated_and_allow_idle_deployment(self):
        queued = {"conversions": [{"session_id": "future-conversion", "status": "queued"}],
                  "scans": [{"session_id": "future-scan", "status": "queued"}]}
        self.tasks.return_value = queued
        original = copy.deepcopy(queued)
        manifest = json.loads(deployment.deploy(self.stage, 1).read_text(encoding="utf-8"))
        self.assertEqual(manifest["state"], "committed")
        self.assertEqual(queued, original)
        self.assert_parents_resumed()

    def test_reverse_symlink_direction_is_changed_without_cycle(self):
        manifest_path = deployment.deploy(self.stage, 1)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["state"], "committed")
        for name in deployment.FILES:
            self.assertFalse((self.runtime / name).is_symlink())
            self.assertTrue((self.release / name).is_symlink())
            self.assertEqual((self.release / name).resolve(strict=True), self.runtime / name)
            self.assertEqual((self.release / name).read_bytes(), (self.stage / name).read_bytes())
        self.assertEqual((self.release / "replay_static" / deployment.STATIC_FILE).read_text(), "new js")
        self.assertEqual((self.release / "replay_static/index.html").read_text(), "<html>original</html>")
        self.assert_parents_resumed()

    def test_failure_while_freezing_resumes_every_attempted_parent(self):
        self.freeze.side_effect = [None, RuntimeError("freeze failed")]
        original_release, original_runtime = self.snapshot(self.release), self.snapshot(self.runtime)
        with self.assertRaisesRegex(RuntimeError, "freeze failed"):
            deployment.deploy(self.stage, 1)
        self.assertEqual(self.snapshot(self.release), original_release)
        self.assertEqual(self.snapshot(self.runtime), original_runtime)
        self.assert_parents_resumed()
        self.terminate.assert_not_called()

    def test_mid_install_failure_restores_original_bytes_and_reverse_links(self):
        original_release, original_runtime = self.snapshot(self.release), self.snapshot(self.runtime)
        real_replace = deployment.replace_file
        calls = 0

        def fail_second(source, target, deployment_id):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("injected install failure")
            return real_replace(source, target, deployment_id)

        with patch.object(deployment, "replace_file", side_effect=fail_second):
            with self.assertRaisesRegex(RuntimeError, "injected install failure"):
                deployment.deploy(self.stage, 1)
        self.assertEqual(self.snapshot(self.release), original_release)
        self.assertEqual(self.snapshot(self.runtime), original_runtime)
        manifest_path, = self.stage.glob("deployment_*/manifest.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["state"], "rolled_back")
        for saved in manifest["files"]:
            self.assertEqual(deployment.digest(saved["backup"]), saved["sha256"])
        self.assert_parents_resumed()

    def test_checksum_mismatch_never_overwrites_target_or_source(self):
        name = deployment.FILES[0]
        source, target = self.stage / name, self.runtime / name
        source_bytes, original_link, target_bytes = source.read_bytes(), target.readlink(), target.read_bytes()
        actual_digest = deployment.digest

        def bad_copy_digest(path):
            return "incorrect" if ".deploy-" in Path(path).name else actual_digest(path)

        with patch.object(deployment, "digest", side_effect=bad_copy_digest):
            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                deployment.replace_file(source, target, "test")
        self.assertEqual(source.read_bytes(), source_bytes)
        self.assertEqual(target.readlink(), original_link)
        self.assertEqual(target.read_bytes(), target_bytes)

    def test_tampered_rollback_backup_does_not_destroy_current_file(self):
        backup = self.stage / "backups"
        backup.mkdir()
        target = self.release / deployment.FILES[0]
        saved = deployment.capture_file(target, backup, "original")
        Path(saved["backup"]).write_text("tampered", encoding="utf-8")
        target.write_text("current valid deployed content", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "backup checksum mismatch"):
            deployment.restore_file(saved, "test")
        self.assertEqual(target.read_text(), "current valid deployed content")

    def test_resume_error_does_not_skip_remaining_parents(self):
        self.freeze.side_effect = [None, RuntimeError("freeze failed")]
        failed_pid = self.services["server"]["parent"]["pid"]

        def resume(saved, sig):
            if saved["pid"] == failed_pid and sig == signal.SIGCONT:
                raise RuntimeError("pid identity changed")
            return True

        self.signals.side_effect = resume
        with self.assertRaisesRegex(RuntimeError, "freeze failed"):
            deployment.deploy(self.stage, 1)
        self.assert_parents_resumed()

    def test_successful_install_with_resume_error_does_not_claim_success(self):
        parent_pid = self.services["server"]["parent"]["pid"]
        resume_count = 0

        def resume(saved, sig):
            nonlocal resume_count
            if saved["pid"] == parent_pid and sig == signal.SIGCONT:
                resume_count += 1
                if resume_count > 1:
                    raise RuntimeError("final resume failed")
            return True

        self.signals.side_effect = resume
        with self.assertRaisesRegex(RuntimeError, "cleanup needs manual recovery"):
            deployment.deploy(self.stage, 1)
        manifest_path, = self.stage.glob("deployment_*/manifest.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["state"], "resume_failed_manual_recovery_required")
        self.assertEqual(manifest["state_before_resume_failure"], "committed")
        self.assert_parents_resumed()


if __name__ == "__main__":
    unittest.main()
