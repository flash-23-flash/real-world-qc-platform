"""Build isolated recorder bundles; never start ROS or modify a robot."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("robot_deploy_bundle", REPO / "ops/robot_deploy_bundle.py")
bundle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bundle)


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.repo = self.base / "repo"
        self.destination = self.base / "bundle"
        files = ["robot/recorder/run_recorder_foreground.py", "robot/recorder/robot_profile.py",
                 "conversion/pipeline_common.py", "robot/recorder/config/rec.conf",
                 *["robot/recorder/config/" + name for name in bundle.SHARED_CONFIGS]]
        files.extend("transfer/" + name for name in bundle.TRANSFER_MODULES)
        files.extend("robot/recorder/scripts/" + name for name in bundle.RECORDER_SCRIPTS)
        files.extend("robot/recorder/static/" + name for name in bundle.STATIC_FILES)
        for relative in files:
            target = self.repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / relative, target)
        shutil.copyfile(REPO / "robot/recorder/config/rec_ex002.conf",
                        self.repo / "robot/recorder/config/rec_ex002.conf")
        self.options = dict(runtime_root="/opt/vln-recorder", output="/data/vln-recordings",
                            robot_id="new-robot-01", model="ex001")
        self.credentials = self.base / "private.json"
        self.credentials.write_text(json.dumps({"MINIO_ENDPOINT": "minio.internal:9000",
                                               "MINIO_ACCESS_KEY": "fixture-access",
                                               "MINIO_SECRET_KEY": "fixture-secret",
                                               "MINIO_BUCKET": "vln-recordings"}), encoding="utf-8")
        self.credentials.chmod(0o600)
        self.key = self.base / "public.pem"
        self.key.write_bytes(b"-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(
            bytes.fromhex("302a300506032b6570032100") + bytes(range(32))) + b"\n-----END PUBLIC KEY-----\n")

    def build(self, **changes):
        return bundle.build_bundle(self.repo, self.destination, **(self.options | changes))

    def enabled(self, **changes):
        return self.build(return_enabled=True, credentials=self.credentials, receipt_key=self.key, **changes)

    def test_flattened_imports_and_worker_cli(self):
        manifest = self.build()
        self.assertFalse(manifest["return_enabled"])
        result = subprocess.run([sys.executable, str(self.destination / "robot_return_worker.py"), "--help"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--output", result.stdout)
        result = subprocess.run([sys.executable, str(self.destination / "run_recorder_foreground.py"), "--help"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run([sys.executable, str(self.destination / "recorder_integrated/scripts/web_recorder.py"), "--help"],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_local_mode_has_no_secrets_and_never_starts_recording(self):
        self.build()
        profile = json.loads((self.destination / "robot_profile.json").read_text())
        self.assertFalse(profile["recorder"]["return_worker"])
        self.assertFalse(profile["recorder"]["all_topics"])
        self.assertTrue(profile["storage_policy"]["disk_only"])
        self.assertFalse((self.destination / "credentials.json").exists())
        self.assertFalse((self.destination / "keys").exists())
        launch = (self.destination / "launch.sh").read_text()
        self.assertIn("exec /usr/bin/python3 /opt/vln-recorder/run_recorder_foreground.py", launch)
        self.assertNotIn("ros2 bag record", launch)
        self.assertNotIn("api/record/start", launch)

    def test_return_enabled_bundle_still_holds_new_dagger_and_allows_ordinary_recordings(self):
        self.enabled()
        policy = json.loads((self.destination / "return_policy.json").read_text())
        self.assertEqual(policy["dagger_mode"], "local_only")
        self.assertEqual(policy["output_root"], self.options["output"])
        self.assertEqual(policy["manual_release_sessions"], [])
        # Exercise the real module loaded from the standalone runtime, not from
        # the source tree: a missing bundle dependency must fail this check.
        result = subprocess.run([sys.executable, "-c",
            "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from robot_return_policy import hold_reason; "
            "out=Path('/data/vln-recordings'); session=out/'raw/new_dagger'; "
            "assert hold_reason(session,out,sys.argv[1],{'task_type':'DAgger','started_at':'2099-01-01T00:00:00Z'},{}); "
            "assert hold_reason(session,out,sys.argv[1],{'task_type':'PointNav'}, {}) is None",
            str(self.destination)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_upgrade_preserves_dagger_cutoff_and_explicit_releases(self):
        original = {"schema_version": "vln-return-policy-1", "dagger_mode": "local_only",
                    "output_root": self.options["output"], "effective_at": "2026-11-10T00:00:00Z",
                    "existing_dagger_sessions": [], "manual_release_sessions": ["raw/431/day/dagger_old"]}
        self.build(existing_return_policy=original)
        self.assertEqual(json.loads((self.destination / "return_policy.json").read_text()), original)

    def test_invalid_previous_return_policy_rejected_before_bundle_creation(self):
        original = bundle.return_policy(self.options["output"])
        for changes in ({"output_root": "/wrong/output"}, {"effective_at": "bad-time"},
                        {"effective_at": "2026-11-10T00:00:00"}, {"manual_release_sessions": "raw/id"},
                        {"manual_release_sessions": ["../escape"]}, {"dagger_mode": "automatic"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.build(existing_return_policy=original | changes)
            self.assertFalse(self.destination.exists())

    def test_real_ex002_camera_profile_is_copied_without_ex001_substitution(self):
        self.build(model="ex002")
        config = (self.destination / "recorder_integrated/config/rec_ex002.conf").read_text(encoding="utf-8")
        for topic in ("/camera/head_left_eye/image_compressed/h26x", "/camera/head_right_eye/image_compressed/h26x",
                      "/camera/back/image_compressed/h26x", "/camera/head_stereo_eye/depth/compressed"):
            self.assertIn(topic, config)
        self.assertEqual(config, (REPO / "robot/recorder/config/rec_ex002.conf").read_text(encoding="utf-8"))

    def test_return_configuration_is_private_and_public_key_is_preserved(self):
        manifest = self.enabled()
        profile = json.loads((self.destination / "robot_profile.json").read_text())
        self.assertTrue(profile["recorder"]["return_worker"])
        self.assertFalse(profile["storage_policy"]["disk_only"])
        self.assertEqual((self.destination / "keys/cpfs_receipt_ed25519.pub.pem").read_bytes(), self.key.read_bytes())
        for path in (self.destination / "robot_profile.json", self.destination / "deployment_manifest.json",
                     self.destination / "launch.sh"):
            self.assertNotIn("fixture-secret", path.read_text())
            self.assertNotIn("fixture-access", path.read_text())
        self.assertNotIn("credentials.json", manifest["files"])
        self.assertEqual(json.loads((self.destination / "credentials.json").read_text())["MINIO_SECURE"], "0")
        if os.name == "posix":
            self.assertEqual((self.destination / "credentials.json").stat().st_mode & 0o777, 0o600)
            self.assertEqual((self.destination / "keys/cpfs_receipt_ed25519.pub.pem").stat().st_mode & 0o777, 0o444)

    def test_explicit_allowlist_excludes_machine_files_and_unselected_config(self):
        folder = self.repo / "robot/recorder"
        for relative in ("credentials.json", "robot_profile.json", "keys/private.pem", "config/private.json",
                         "scripts/local_secret.py", "static/private.txt"):
            path = folder / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("must-not-copy", encoding="utf-8")
        self.build(model="EX002")
        profile = json.loads((self.destination / "robot_profile.json").read_text())
        self.assertEqual(profile["recorder"]["config"], "recorder_integrated/config/rec_ex002.conf")
        self.assertFalse((self.destination / "recorder_integrated/config/rec.conf").exists())
        for path in self.destination.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"must-not-copy", path.read_bytes())

    def test_launch_preserves_mount_guards_and_uses_explicit_ros_settings(self):
        self.build(ros_setup="/opt/ros/humble/setup.bash", robot_setup="/opt/xr/bot/setup.bash",
                   ros_domain_id=16, rmw_implementation="rmw_cyclonedds_cpp")
        text = (self.destination / "launch.sh").read_text()
        self.assertIn("export VLN_ROS_SETUP=/opt/ros/humble/setup.bash", text)
        self.assertIn("export ROS_DOMAIN_ID=16", text)
        self.assertIn("export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp", text)
        self.assertIn("unset MINIO_ACCESS_KEY", text)
        self.assertIn("VLN_RECORD_OUTPUT", text)
        self.assertNotIn("VLN_RECORDING_MOUNT", text)
        self.assertNotIn("VLN_RECORDING_FS_UUID", text)
        self.assertIn("unset VLN_PROFILE", text)

    def test_shell_paths_are_quoted(self):
        self.build(runtime_root="/opt/recorder's code", ros_setup="/opt/ros setup/setup.bash")
        text = (self.destination / "launch.sh").read_text()
        self.assertIn("'\"'\"'", text)
        self.assertIn("VLN_ROS_SETUP='/opt/ros setup/setup.bash'", text)

    def test_explicit_no_robot_overlay_and_private_webdeps(self):
        self.build(robot_setup="none")
        text = (self.destination / "launch.sh").read_text()
        self.assertIn("export VLN_ROBOT_SETUP=none", text)
        self.assertIn("bundle_webdeps=/opt/vln-recorder/webdeps", text)
        self.assertIn('export PYTHONPATH="$bundle_webdeps${PYTHONPATH:+:$PYTHONPATH}"', text)

    def test_windows_checkout_shell_endings_are_normalized(self):
        source = self.repo / "robot/recorder/scripts/run_web.sh"
        source.write_bytes(source.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        self.build()
        self.assertNotIn(b"\r\n", (self.destination / "recorder_integrated/scripts/run_web.sh").read_bytes())

    @unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "Linux bash execution")
    def test_launch_cleans_foreign_profile_overrides_without_losing_mount_guards(self):
        runtime = self.destination.as_posix()
        self.build(runtime_root=runtime, ros_domain_id=16, rmw_implementation="rmw_cyclonedds_cpp")
        (self.destination / "webdeps").mkdir()
        # Replace only the isolated test fixture's foreground program with an
        # environment reporter; no HTTP server, ROS command or bag is started.
        (self.destination / "run_recorder_foreground.py").write_text(
            "import json, os, sys\nprint(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ)}))\n",
            encoding="utf-8")
        launcher = self.destination / "launch.sh"
        launch_text = launcher.read_text()
        self.assertIn("exec /usr/bin/python3 ", launch_text)
        # This test only executes the environment reporter. CI/test containers
        # need not have the robot's fixed ROS system Python installation.
        launcher.write_text(launch_text.replace("exec /usr/bin/python3 ",
                                               "exec " + shlex.quote(sys.executable) + " ", 1),
                            encoding="utf-8")
        environment = os.environ | {"VLN_PROFILE": "/wrong/profile.json", "VLN_PIPELINE_ROOT": "/wrong",
                                    "VLN_RECORD_OUTPUT": "/wrong/output", "VLN_DISK_ONLY": "0",
                                    "MINIO_ACCESS_KEY": "wrong-private-key", "MINIO_SECRET_KEY": "wrong-secret",
                                    "VLN_RECORDING_MOUNT": "/mounted/data", "VLN_RECORDING_FS_UUID": "known-uuid",
                                    "PYTHONPATH": "/existing/ros/pythonpath",
                                    "ROS_DOMAIN_ID": "99", "RMW_IMPLEMENTATION": "rmw_wrong"}
        result = subprocess.run(["/bin/bash", str(self.destination / "launch.sh")], env=environment,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual(value["argv"], ["--profile", runtime + "/robot_profile.json"])
        for name in ("VLN_PROFILE", "VLN_PIPELINE_ROOT", "VLN_RECORD_OUTPUT", "VLN_DISK_ONLY",
                     "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY"):
            self.assertNotIn(name, value["env"])
        self.assertEqual(value["env"]["VLN_RECORDING_MOUNT"], "/mounted/data")
        self.assertEqual(value["env"]["VLN_RECORDING_FS_UUID"], "known-uuid")
        self.assertEqual(value["env"]["ROS_DOMAIN_ID"], "16")
        self.assertEqual(value["env"]["RMW_IMPLEMENTATION"], "rmw_cyclonedds_cpp")
        self.assertEqual(value["env"]["PYTHONPATH"], runtime + "/webdeps:/existing/ros/pythonpath")

    def test_rejects_invalid_settings_without_writing(self):
        for changes in ({"runtime_root": "relative"}, {"runtime_root": "/"}, {"output": "/opt/vln-recorder/raw"},
                        {"runtime_root": "/data/vln-recordings/code"}, {"output": "/data/../elsewhere"},
                        {"host": "robot.internal"}, {"host": "239.1.1.1"}, {"host": "::1"},
                        {"robot_id": "../robot"}, {"port": 0}, {"port": True}, {"port": 65536},
                        {"model": "thor"}, {"storage": "unknown"}, {"return_enabled": "false"},
                        {"ros_domain_id": 233}, {"ros_domain_id": True}, {"robot_setup": "relative"},
                        {"rmw_implementation": "rmw_cpp;bad"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.build(**changes)
            self.assertFalse(self.destination.exists())

    def test_missing_source_does_not_publish_partial_bundle(self):
        (self.repo / "transfer/cpfs_receipt.py").unlink()
        with self.assertRaises(ValueError):
            self.build()
        self.assertFalse(self.destination.exists())

    def test_existing_data_is_not_overwritten(self):
        self.destination.mkdir()
        marker = self.destination / "preserve"
        marker.write_text("existing", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "new or empty"):
            self.build()
        self.assertEqual(marker.read_text(), "existing")

    def test_empty_destination_supported(self):
        self.destination.mkdir()
        self.build()
        self.assertTrue((self.destination / "launch.sh").is_file())

    def test_return_requires_both_private_credentials_and_existing_public_key(self):
        for changes in ({"return_enabled": True}, {"return_enabled": True, "credentials": self.credentials},
                        {"credentials": self.credentials}, {"receipt_key": self.key}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.build(**changes)
        self.assertFalse(self.destination.exists())

    def test_credentials_errors_are_sanitized(self):
        baseline = json.loads(self.credentials.read_text())
        values = ["fixture-secret MALFORMED", [], baseline | {"PRIVATE_TOKEN": "fixture-secret"},
                  baseline | {"MINIO_ENDPOINT": "http://fixture-secret@host"},
                  baseline | {"MINIO_SECRET_KEY": "<secret-key>"},
                  baseline | {"MINIO_ACCESS_KEY": "changeme"},
                  baseline | {"MINIO_BUCKET": "<bucket>"},
                  baseline | {"MINIO_BUCKET": "bucket"},
                  baseline | {"MINIO_PREFIX": "../../escape"},
                  baseline | {"MINIO_SECURE": "maybe"}, baseline | {"MINIO_ACCESS_KEY": True}]
        for value in values:
            self.credentials.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
            with self.subTest(value_type=type(value).__name__), self.assertRaises(ValueError) as caught:
                self.enabled()
            self.assertNotIn("fixture-secret", str(caught.exception))
            self.assertFalse(self.destination.exists())

    def test_rejects_private_or_non_ed25519_key(self):
        for raw in (b"-----BEGIN PRIVATE KEY-----\nfixture-secret\n-----END PRIVATE KEY-----\n",
                    b"-----BEGIN PUBLIC KEY-----\nYWJj\n-----END PUBLIC KEY-----\n"):
            self.key.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "Ed25519") as caught:
                self.enabled()
            self.assertNotIn("fixture-secret", str(caught.exception))
            self.assertFalse(self.destination.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_credentials_mode_must_be_0600(self):
        self.credentials.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "0600"):
            self.enabled()
        self.assertFalse(self.destination.exists())

    @unittest.skipUnless(os.name == "posix", "symlink test")
    def test_symlink_source_and_destination_rejected(self):
        source = self.repo / "transfer/cpfs_receipt.py"
        source.unlink()
        source.symlink_to(REPO / "transfer/cpfs_receipt.py")
        with self.assertRaisesRegex(ValueError, "symlinks"):
            self.build()
        source.unlink()
        shutil.copyfile(REPO / "transfer/cpfs_receipt.py", source)
        self.destination.symlink_to(self.repo, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlinks"):
            self.build()


if __name__ == "__main__":
    unittest.main()
