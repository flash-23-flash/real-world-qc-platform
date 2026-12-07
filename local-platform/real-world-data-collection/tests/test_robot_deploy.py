"""Installer transaction tests. All service/Docker commands are mocked."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ops"))
import robot_deploy as deploy


class MountAndPathsTests(unittest.TestCase):
    def test_longest_mount_wins_and_nested_readonly_is_rejected(self):
        mounts = [{"Destination": "/data", "Source": "/data", "Type": "bind", "RW": True},
                  {"Destination": "/data/recordings", "Source": "/data/recordings", "Type": "bind", "RW": False}]
        for order in (mounts, list(reversed(mounts))):
            self.assertFalse(deploy.same_path_bind(order, Path("/data/recordings/raw")))
            self.assertTrue(deploy.same_path_bind(order, Path("/data/code/releases")))

    def test_different_source_volume_or_uncovered_mount_is_rejected(self):
        for mount in ({"Destination": "/data", "Source": "/host/data", "Type": "bind", "RW": True},
                      {"Destination": "/data", "Source": "/data", "Type": "volume", "RW": True},
                      {"Destination": "/data", "Source": "/data", "Type": "bind", "RW": "true"},
                      {"Destination": "/other", "Source": "/other", "Type": "bind", "RW": True}):
            with self.subTest(mount=mount):
                self.assertFalse(deploy.same_path_bind([mount], Path("/data/recordings")))
        self.assertFalse(deploy.same_path_bind([], Path("/data/recordings")))

    def test_exact_writable_mount_and_nested_writable_override(self):
        mounts = [{"Destination": "/data", "Source": "/data", "Type": "bind", "RW": False},
                  {"Destination": "/data/recordings", "Source": "/data/recordings", "Type": "bind", "RW": True}]
        self.assertTrue(deploy.same_path_bind(mounts, Path("/data/recordings")))
        self.assertTrue(deploy.same_path_bind(mounts, Path("/data/recordings/raw")))

    def test_path_traversal_and_shell_strings_are_rejected(self):
        for value in ("/", "relative", "/data/../other", "//data/path", "/data/with space",
                      "/data/$(touch_bad)", "/data/a;bad", "/data\n/evil", "/data/with'quote"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                deploy.clean_path(value)
        with patch.object(Path, "is_symlink", return_value=False):
            self.assertEqual(deploy.clean_path("/data/robot-01"), Path("/data/robot-01"))

    def test_symlink_in_parent_is_rejected(self):
        with patch.object(Path, "is_symlink", lambda path: path == Path("/data")):
            with self.assertRaisesRegex(ValueError, "symlinks"):
                deploy.clean_path("/data/recordings")

    def test_unmanaged_unit_and_symlink_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "service"
            path.write_text("owned by another team", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unmanaged"):
                deploy.assert_owned_file(path)
            path.write_text(deploy.MARKER, encoding="utf-8")
            with patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaisesRegex(ValueError, "symlink"):
                    deploy.assert_owned_file(path)


class UnitAndDigestTests(unittest.TestCase):
    def test_native_service_execs_signal_helper_as_selected_user(self):
        text = deploy.unit_text(Path("/opt/vln/releases/test"), container="", user="xr")
        self.assertIn("User=xr\n", text)
        self.assertIn(json.dumps(str(Path("/opt/vln/releases/test") / "robot_service_control.py")), text)
        self.assertIn('"run" "--release"', text)
        self.assertIn('"stop" "--release"', text)
        self.assertIn("KillMode=mixed\n", text)
        self.assertIn("TimeoutStopSec=180\n", text)
        self.assertNotIn('"/usr/bin/docker"', text)
        self.assertNotIn("ros2 bag record", text)

    def test_docker_service_uses_owned_signal_helper_and_explicit_mount_env(self):
        text = deploy.unit_text(Path("/opt/vln/releases/test"), container="robot_ros", user="xr",
                                mount="/mnt/recordings", fs_uuid="1234-ABCD")
        self.assertNotIn("User=xr\n", text)
        self.assertIn("docker.service", text)
        self.assertIn('"/usr/bin/docker" "exec"', text)
        self.assertIn('"--env" "VLN_RECORDING_MOUNT=/mnt/recordings"', text)
        self.assertIn('"--env" "VLN_RECORDING_FS_UUID=1234-ABCD"', text)
        self.assertEqual(text.count('"robot_ros"'), 2)
        self.assertIn('"run" "--release"', text)
        self.assertIn('"stop" "--release"', text)
        self.assertNotIn("docker stop", text)
        self.assertNotIn("pkill", text)

    def test_source_digest_has_explicit_model_allowlist_and_ignores_machine_secrets(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            names = ["robot/recorder/run_recorder_foreground.py", "robot/recorder/robot_profile.py",
                     "conversion/pipeline_common.py", "ops/robot_deploy.py", "ops/robot_deploy_bundle.py",
                     "ops/robot_service_control.py", *["robot/recorder/config/" + name for name in deploy.SHARED_CONFIGS],
                     "robot/recorder/config/rec.conf", "robot/recorder/config/rec_ex002.conf"]
            names += ["transfer/" + name for name in deploy.TRANSFER_MODULES]
            names += ["robot/recorder/scripts/" + name for name in deploy.RECORDER_SCRIPTS]
            names += ["robot/recorder/static/" + name for name in deploy.STATIC_FILES]
            for name in names:
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((name + "\n").encode())
            original = deploy.source_digest(repo, "ex001")
            (repo / "README.md").write_text("documentation changed", encoding="utf-8")
            (repo / "robot/recorder/credentials.json").write_text("private values", encoding="utf-8")
            (repo / "robot/recorder/config/rec_ex002.conf").write_text("ex002 changed", encoding="utf-8")
            self.assertEqual(deploy.source_digest(repo, "ex001"), original)
            selected = repo / "robot/recorder/config/rec.conf"
            selected.write_bytes(selected.read_bytes().replace(b"\n", b"\r\n"))
            self.assertEqual(deploy.source_digest(repo, "ex001"), original)
            selected.write_text("selected topics changed", encoding="utf-8")
            self.assertNotEqual(deploy.source_digest(repo, "ex001"), original)


class PreflightOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root, self.output, self.repo = (self.base / name for name in ("install", "recordings", "repo"))
        for path in (self.root, self.output, self.repo / "robot/recorder/scripts"):
            path.mkdir(parents=True)
        (self.repo / "robot/recorder/scripts/run_web.sh").write_text("# runtime probe fixture\n", encoding="utf-8")
        self.args = deploy.parser().parse_args(["--robot-id", "robot-01", "--model", "ex001", "--local-only",
                                               "--user", "xr", "--install-root", str(self.root),
                                               "--output", str(self.output), "--check-only"])
        self.stack.enter_context(patch.object(deploy, "UNIT_PATH", self.base / "unit"))
        self.stack.enter_context(patch.object(deploy, "CTL_PATH", self.base / "ctl"))
        self.stack.enter_context(patch.object(deploy.sys, "platform", "linux"))
        self.stack.enter_context(patch.object(deploy.os, "geteuid", return_value=0, create=True))
        if os.name != "posix":
            self.stack.enter_context(patch.object(deploy, "clean_path", side_effect=Path))
        self.stack.enter_context(patch.dict(sys.modules, {"pwd": types.SimpleNamespace(
            getpwnam=lambda _: types.SimpleNamespace(pw_uid=1000, pw_gid=1000))}))
        original_is_dir = Path.is_dir
        self.stack.enter_context(patch.object(Path, "is_dir", lambda path:
            True if path == Path("/run/systemd/system") else original_is_dir(path)))
        self.stack.enter_context(patch.object(deploy.shutil, "which", return_value="/fake/command"))
        self.stack.enter_context(patch.object(deploy.shutil, "disk_usage",
                                               return_value=types.SimpleNamespace(free=100_000_000_000)))
        self.stack.enter_context(patch.dict(os.environ, {"VLN_RECORDING_MOUNT": "", "VLN_RECORDING_FS_UUID": ""}))
        self.stack.enter_context(patch.object(deploy, "active", return_value=False))
        self.stack.enter_context(patch.object(deploy, "port_free"))
        self.command = self.stack.enter_context(patch.object(deploy, "command"))
        probe = {"ros_setup": "/opt/ros/humble/setup.bash", "robot_setup": "none", "ros_domain_id": "16",
                 "rmw_implementation": "", "yaml_available": True, "uid": 1000, "gid": 1000}
        self.runtime = self.stack.enter_context(patch.object(deploy, "runtime_command", return_value=
            subprocess.CompletedProcess([], 0, json.dumps(probe), "")))

    def failed_first_build(self):
        release = self.root / "releases/failed-build"
        release.mkdir(parents=True)
        (release / "partial.py").write_text("# kept for diagnosis\n", encoding="utf-8")
        (self.root / ".installer.json").write_text(json.dumps({"schema": deploy.SCHEMA, "root": str(self.root)}),
                                                    encoding="utf-8")

    def test_owned_partial_first_install_can_retry_preflight_without_mutation(self):
        self.failed_first_build()
        before = {str(path): path.read_bytes() for path in self.base.rglob("*") if path.is_file()}
        root, output, previous, *_ = deploy.preflight(self.args, self.repo)
        self.assertEqual(root, self.root)
        self.assertEqual(output, self.output)
        self.assertIsNone(previous)
        self.assertEqual(before, {str(path): path.read_bytes() for path in self.base.rglob("*") if path.is_file()})
        self.command.assert_not_called()

    def test_partial_directory_without_ownership_marker_is_rejected(self):
        self.failed_first_build()
        (self.root / ".installer.json").unlink()
        with self.assertRaisesRegex(ValueError, "not managed"):
            deploy.preflight(self.args, self.repo)
        self.runtime.assert_not_called()

    def test_foreign_or_extra_marker_fields_do_not_grant_ownership(self):
        self.failed_first_build()
        for marker in ({"schema": deploy.SCHEMA, "root": "/different/installation"},
                       {"schema": "foreign", "root": str(self.root)},
                       {"schema": deploy.SCHEMA, "root": str(self.root), "unexpected": True}):
            (self.root / ".installer.json").write_text(json.dumps(marker), encoding="utf-8")
            with self.subTest(marker=marker), self.assertRaisesRegex(ValueError, "ownership marker"):
                deploy.preflight(self.args, self.repo)
        self.runtime.assert_not_called()


class InstallTransactionTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root = self.base / "install"
        self.output = self.base / "recordings"
        self.repo = self.base / "repo"
        self.root.mkdir()
        self.output.mkdir()
        (self.repo / "ops").mkdir(parents=True)
        (self.repo / "ops/robot_service_control.py").write_text("# service control\n", encoding="utf-8")
        self.unit = self.base / "vln-recorder.service"
        self.ctl = self.base / "vln-recorderctl"
        self.stack.enter_context(patch.object(deploy, "UNIT_PATH", self.unit))
        self.stack.enter_context(patch.object(deploy, "CTL_PATH", self.ctl))
        if os.name != "posix":
            # Transaction fixtures use Windows temporary paths. The independent
            # path tests above still exercise the actual Linux-path validator.
            self.stack.enter_context(patch.object(deploy, "clean_path", side_effect=Path))
        self.args = argparse.Namespace(robot_id="robot-01", model="ex001", host="0.0.0.0", port=8081,
                                       storage="mcap", container="", user="xr", local_only=True,
                                       credentials=None, receipt_public_key=None, ros_setup="/opt/ros/humble/setup.bash",
                                       robot_setup="none", ros_domain_id=16, rmw_implementation="",
                                       check_only=False, restart=False)
        self.config = dict(robot_id=self.args.robot_id, model="ex001", host="0.0.0.0", port=8081,
                           return_enabled=False, recording_mount="", recording_fs_uuid="")
        self.probe = {"yaml_available": True}
        self.previous = None
        self.is_active = False
        self.is_enabled = False
        self.calls = []
        self.command_mock = self.stack.enter_context(patch.object(deploy, "command", side_effect=self.command))
        self.active_mock = self.stack.enter_context(patch.object(deploy, "active", side_effect=lambda: self.is_active))
        self.runtime_mock = self.stack.enter_context(patch.object(deploy, "runtime_command"))
        self.preflight = self.stack.enter_context(patch.object(deploy, "preflight", side_effect=self.preflight_result))
        self.digest = self.stack.enter_context(patch.object(deploy, "source_digest", return_value="new-source"))
        self.secrets = self.stack.enter_context(patch.object(deploy, "secrets_match", return_value=True))
        self.idle = self.stack.enter_context(patch.object(deploy, "idle_guard"))
        self.health = self.stack.enter_context(patch.object(deploy, "healthy", return_value={"phase": "idle"}))
        self.bundle = self.stack.enter_context(patch.object(deploy, "build_bundle", side_effect=self.build_bundle))
        self.stack.enter_context(patch.object(deploy.os, "chown", create=True))
        self.stack.enter_context(patch.object(deploy.shutil, "which", return_value=None))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.raw = self.output / "existing.mcap"
        self.raw.write_bytes(b"existing raw recording; must not change")

    def preflight_result(self, *_):
        return self.root, self.output, self.previous, self.config, self.probe, 1000, 1000

    def build_bundle(self, repo, release, **_):
        release.mkdir()
        (release / "run_recorder_foreground.py").write_text("# test fixture\n", encoding="utf-8")
        (release / "robot_profile.json").write_text("{}\n", encoding="utf-8")

    def command(self, argv, **_):
        self.calls.append(list(argv))
        if argv[:2] == ["systemctl", "is-enabled"]:
            return subprocess.CompletedProcess(argv, 0 if self.is_enabled else 1, "", "")
        if argv[:2] == ["systemctl", "stop"]:
            self.is_active = False
        elif argv[:2] == ["systemctl", "start"]:
            self.is_active = True
        elif argv[:2] == ["systemctl", "enable"]:
            self.is_enabled = True
            self.is_active = "--now" in argv
        elif argv[:2] == ["systemctl", "disable"]:
            self.is_enabled = False
        return subprocess.CompletedProcess(argv, 0, "", "")

    def old_installation(self, *, same=False, active=True, enabled=True):
        release = self.root / "releases/old"
        release.mkdir(parents=True)
        self.previous = dict(schema=deploy.SCHEMA, unit=deploy.UNIT, release=str(release), robot_id="robot-01",
                             output_root=str(self.output), host="0.0.0.0", port=8081,
                             config=dict(self.config), source_digest="new-source" if same else "old-source")
        self.unit.write_text(deploy.MARKER + "\nOLD UNIT\n", encoding="utf-8")
        self.ctl.write_text(deploy.MARKER + "\nOLD WRAPPER\n", encoding="utf-8")
        (self.root / "robot_service_control.py").write_text("old control\n", encoding="utf-8")
        (self.root / "deployment_state.json").write_text(json.dumps(self.previous), encoding="utf-8")
        self.is_active, self.is_enabled = active, enabled

    def snapshot(self):
        return {str(path.relative_to(self.base)): path.read_bytes() for path in self.base.rglob("*") if path.is_file()}

    def test_changed_config_requires_restart_without_mutation(self):
        self.old_installation(same=True)
        self.previous["config"] = self.config | {"port": 8082}
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "--restart"):
            deploy.install(self.args, self.repo)
        self.assertEqual(before, self.snapshot())
        self.bundle.assert_not_called()
        self.command_mock.assert_not_called()

    def test_changed_source_requires_restart(self):
        self.old_installation(same=False)
        with self.assertRaisesRegex(RuntimeError, "--restart"):
            deploy.install(self.args, self.repo)
        self.bundle.assert_not_called()

    def test_identical_active_installation_is_idempotent(self):
        self.old_installation(same=True)
        before = self.snapshot()
        deploy.install(self.args, self.repo)
        self.assertEqual(before, self.snapshot())
        self.bundle.assert_not_called()
        self.runtime_mock.assert_not_called()
        self.command_mock.assert_not_called()
        self.health.assert_called_once_with(self.previous)

    def test_identical_stopped_installation_only_starts_existing_service(self):
        self.old_installation(same=True, active=False)
        before = self.snapshot()
        deploy.install(self.args, self.repo)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.calls, [["systemctl", "start", deploy.UNIT]])
        self.bundle.assert_not_called()

    def test_check_only_never_mutates_or_installs_missing_dependencies(self):
        self.args.check_only = True
        self.probe["yaml_available"] = False
        before = self.snapshot()
        deploy.install(self.args, self.repo)
        self.assertEqual(before, self.snapshot())
        self.bundle.assert_not_called()
        self.runtime_mock.assert_not_called()
        self.command_mock.assert_not_called()
        self.health.assert_not_called()

    def test_busy_old_recording_blocks_update_before_copy_or_stop(self):
        self.old_installation()
        self.args.restart = True
        self.idle.side_effect = RuntimeError("recording in progress")
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "recording in progress"):
            deploy.install(self.args, self.repo)
        self.assertEqual(before, self.snapshot())
        self.command_mock.assert_not_called()
        self.bundle.assert_not_called()

    def test_busy_recheck_after_build_does_not_stop_old_service(self):
        self.old_installation()
        self.args.restart = True
        self.idle.side_effect = [None, RuntimeError("new recording started during build")]
        with self.assertRaisesRegex(RuntimeError, "new recording started"):
            deploy.install(self.args, self.repo)
        self.assertNotIn(["systemctl", "stop", deploy.UNIT], self.calls)
        self.assertEqual(json.loads((self.root / "deployment_state.json").read_text()), self.previous)
        self.assertTrue(self.is_active)

    def test_failed_health_rolls_back_previous_unit_state_and_service(self):
        self.old_installation()
        self.args.restart = True
        self.health.side_effect = RuntimeError("synthetic health failure")
        previous_files = {path: path.read_bytes() for path in (self.unit, self.ctl, self.root / "robot_service_control.py")}
        with self.assertRaisesRegex(RuntimeError, "synthetic health failure"):
            deploy.install(self.args, self.repo)
        for path, content in previous_files.items():
            self.assertEqual(path.read_bytes(), content)
        self.assertEqual(json.loads((self.root / "deployment_state.json").read_text()), self.previous)
        self.assertTrue(self.is_active)
        self.assertTrue(self.is_enabled)
        self.assertEqual(self.raw.read_bytes(), b"existing raw recording; must not change")
        self.assertEqual(self.calls.count(["systemctl", "stop", deploy.UNIT]), 2)
        self.assertEqual(self.calls[-1], ["systemctl", "start", deploy.UNIT])

    def test_failed_first_install_removes_its_public_files_and_disables_service(self):
        self.health.side_effect = RuntimeError("synthetic health failure")
        with self.assertRaisesRegex(RuntimeError, "synthetic health failure"):
            deploy.install(self.args, self.repo)
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.ctl.exists())
        self.assertFalse((self.root / "deployment_state.json").exists())
        self.assertFalse((self.root / "robot_service_control.py").exists())
        self.assertFalse(self.is_active)
        self.assertFalse(self.is_enabled)
        self.assertIn(["systemctl", "disable", deploy.UNIT], self.calls)
        self.assertEqual(self.raw.read_bytes(), b"existing raw recording; must not change")

    def test_new_recording_during_failed_health_prevents_destructive_rollback(self):
        self.old_installation()
        self.args.restart = True
        self.health.side_effect = RuntimeError("synthetic health failure")
        self.idle.side_effect = [None, None, RuntimeError("recording")]
        with self.assertRaisesRegex(RuntimeError, "left running"):
            deploy.install(self.args, self.repo)
        current = json.loads((self.root / "deployment_state.json").read_text())
        self.assertNotEqual(current["release"], self.previous["release"])
        self.assertTrue(self.is_active)
        self.assertEqual(self.calls.count(["systemctl", "stop", deploy.UNIT]), 1)
        self.assertEqual(self.raw.read_bytes(), b"existing raw recording; must not change")

    def test_successful_install_publishes_state_and_enables_only_recorder(self):
        deploy.install(self.args, self.repo)
        current = json.loads((self.root / "deployment_state.json").read_text())
        self.assertEqual(current["schema"], deploy.SCHEMA)
        self.assertEqual(current["source_digest"], "new-source")
        self.assertEqual(current["output_root"], str(self.output))
        self.assertIn(deploy.MARKER, self.unit.read_text())
        self.assertTrue(self.is_active)
        self.assertIn(["systemctl", "enable", "--now", deploy.UNIT], self.calls)
        self.assertEqual(self.raw.read_bytes(), b"existing raw recording; must not change")
        self.health.assert_called_once_with(current)

    def test_upgrade_copies_existing_dagger_policy_to_new_release(self):
        self.old_installation()
        self.args.restart = True
        policy = deploy.return_policy(str(self.output))
        policy.update(effective_at="2026-11-10T00:00:00Z", manual_release_sessions=["raw/431/day/dagger_id"])
        (Path(self.previous["release"]) / "return_policy.json").write_text(json.dumps(policy), encoding="utf-8")
        deploy.install(self.args, self.repo)
        self.assertEqual(self.bundle.call_args.kwargs["existing_return_policy"], policy)

    def test_invalid_existing_policy_blocks_upgrade_without_stopping_old_service(self):
        self.old_installation()
        self.args.restart = True
        (Path(self.previous["release"]) / "return_policy.json").write_text('{"dagger_mode":"automatic"}', encoding="utf-8")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "return policy"):
            deploy.install(self.args, self.repo)
        self.assertEqual(self.snapshot(), before)
        self.bundle.assert_not_called()
        self.command_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
