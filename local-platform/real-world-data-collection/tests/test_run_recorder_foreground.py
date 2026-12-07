"""Isolated entrypoint tests: never start ROS, a container or a recording."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import run_recorder_foreground as runner


class ForegroundRecorderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name).resolve()
        self.root = self.parent / "pipeline"
        self.output = self.parent / "recordings"
        self.root.mkdir()
        self.output.mkdir()
        for name in ("recorder_integrated/scripts/run_web.sh", "recorder_integrated/scripts/web_recorder.py",
                     "recorder_integrated/config/rec.conf", "robot_return_worker.py", "keys/receipt.pem"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("test placeholder\n", encoding="utf-8")
        (self.root / "recorder_integrated/config/navigation_task.json").write_text("{}", encoding="utf-8")
        self.profile = self.root / "robot_profile.json"
        self.value = {"robot_id": "613", "pipeline_root": str(self.root), "output_root": str(self.output),
                      "pipeline_python": sys.executable, "receipt_public_key": str(self.root / "keys/receipt.pem"),
                      "recorder": {"host": "127.0.0.1", "port": 8081, "all_topics": False},
                      "minio": {"endpoint": "minio.invalid:9000"},
                      "storage_policy": {"reserve_gb": 20, "stop_free_gb": 22, "resume_free_gb": 25,
                                         "max_backlog_gb": 50, "max_session_gb": 0}}
        self.save()
        self.credentials = self.root / "credentials.json"
        self.credentials.write_text(json.dumps({"MINIO_ACCESS_KEY": "private-access-fixture",
                                                "MINIO_SECRET_KEY": "private-secret-fixture"}), encoding="utf-8")
        self.credentials.chmod(0o600)
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def save(self):
        self.profile.write_text(json.dumps(self.value), encoding="utf-8")

    def prepare(self):
        return runner.prepare_launch(self.profile, installation_root=self.root)

    def test_default_starts_web_and_worker_but_never_recording(self):
        before = {str(p.relative_to(self.parent)) for p in self.parent.rglob("*")}
        command, env = self.prepare()
        self.assertEqual(command[:2], ["bash", str(self.root / "recorder_integrated/scripts/run_web.sh")])
        self.assertNotIn("--no-return-worker", command)
        self.assertNotIn("--all-topics", command)
        self.assertNotIn("record", command)
        self.assertNotIn("private-secret-fixture", " ".join(command))
        self.assertEqual(env["MINIO_SECRET_KEY"], "private-secret-fixture")
        self.assertEqual(env["VLN_ROBOT_ID"], "613")
        self.assertEqual(env["VLN_RECORD_OUTPUT"], str(self.output))
        self.assertEqual(before, {str(p.relative_to(self.parent)) for p in self.parent.rglob("*")})
        for name, value in (("--reserve-gb", "20.0"), ("--stop-free-gb", "22.0"),
                            ("--resume-free-gb", "25.0"), ("--max-session-gb", "0.0")):
            self.assertEqual(command[command.index(name) + 1], value)

    def test_explicit_disabled_worker_needs_no_credentials_or_key(self):
        self.value["recorder"]["return_worker"] = False
        self.value["storage_policy"]["disk_only"] = True
        self.value["recorder"]["all_topics"] = True
        self.save()
        self.credentials.unlink()
        (self.root / "keys/receipt.pem").unlink()
        command, _ = self.prepare()
        self.assertIn("--no-return-worker", command)
        self.assertIn("--disk-only", command)
        self.assertIn("--all-topics", command)

    def test_string_false_is_rejected(self):
        self.value["recorder"]["return_worker"] = "false"
        self.save()
        with self.assertRaisesRegex(ValueError, "boolean"):
            self.prepare()

    def test_robot_private_ip_bind_is_supported(self):
        self.value["recorder"]["host"] = "192.0.2.10"
        self.save()
        command, _ = self.prepare()
        self.assertEqual(command[command.index("--host") + 1], "192.0.2.10")

    def test_hostname_bind_is_rejected(self):
        self.value["recorder"]["host"] = "robot.internal"
        self.save()
        with self.assertRaisesRegex(ValueError, "literal IP"):
            self.prepare()

    def test_multicast_bind_is_rejected(self):
        self.value["recorder"]["host"] = "239.1.2.3"
        self.save()
        with self.assertRaisesRegex(ValueError, "multicast"):
            self.prepare()

    def test_missing_credentials_rejected_for_enabled_worker(self):
        self.credentials.unlink()
        with self.assertRaisesRegex(ValueError, "private access credentials"):
            self.prepare()

    def test_private_environment_credentials_supported(self):
        self.credentials.unlink()
        os.environ.update(MINIO_ACCESS_KEY="access-env", MINIO_SECRET_KEY="secret-env")
        _, env = self.prepare()
        self.assertEqual(env["MINIO_SECRET_KEY"], "secret-env")

    def test_credentials_only_allow_expected_fields(self):
        self.credentials.write_text('{"PYTHONPATH":"injected"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unsupported field"):
            self.prepare()

    @unittest.skipUnless(os.name == "posix", "POSIX file permission test")
    def test_world_readable_credentials_rejected(self):
        self.credentials.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "group or other"):
            self.prepare()

    def test_pipeline_root_cannot_point_to_another_installation(self):
        self.value["pipeline_root"] = str(self.parent)
        self.save()
        with self.assertRaisesRegex(ValueError, "differs"):
            self.prepare()

    def test_output_cannot_overlap_code(self):
        self.value["output_root"] = str(self.root)
        self.save()
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.prepare()

    def test_missing_output_is_not_created(self):
        self.value["output_root"] = str(self.parent / "missing")
        self.save()
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse((self.parent / "missing").exists())

    def test_relative_and_outside_config_paths_are_rejected(self):
        self.value["recorder"]["config"] = "../recordings/not_config"
        self.save()
        with self.assertRaises(ValueError):
            self.prepare()
        foreign = self.parent / "foreign.conf"
        foreign.write_text("foreign", encoding="utf-8")
        self.value["recorder"]["config"] = str(foreign)
        self.save()
        with self.assertRaisesRegex(ValueError, "inside"):
            self.prepare()

    def test_invalid_policy_rejected(self):
        self.value["storage_policy"]["stop_free_gb"] = 19
        self.save()
        with self.assertRaisesRegex(ValueError, "reserve < stop"):
            self.prepare()

    def test_overlay_requires_existing_absolute_directory(self):
        self.value["recorder"]["pythonpath"] = "relative-overlay"
        self.save()
        with self.assertRaises(ValueError):
            self.prepare()

    def test_valid_overlay_is_scoped_to_child_environment(self):
        overlay = self.root / "deps"
        overlay.mkdir()
        self.value["recorder"]["pythonpath"] = str(overlay)
        self.save()
        _, env = self.prepare()
        self.assertEqual(env["PYTHONPATH"], str(overlay))
        self.assertNotIn("PYTHONPATH", os.environ)

    def test_main_execs_without_spawning_or_secret_output(self):
        command, env = self.prepare()
        with patch.object(runner, "prepare_launch", return_value=(command, env)), \
             patch.object(runner.os, "execvpe") as execute, contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(runner.main(["--profile", str(self.profile)]), 0)
        execute.assert_called_once_with("bash", command, env)
        self.assertEqual(stdout.getvalue(), "")

    def test_startup_errors_do_not_leak_secret_values(self):
        with patch.object(runner, "prepare_launch", side_effect=ValueError("private-secret-fixture")), \
             patch.object(runner.os, "execvpe") as execute, contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(runner.main([]), 1)
        self.assertNotIn("private-secret-fixture", stderr.getvalue())
        execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
