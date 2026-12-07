"""ROS launcher and EX002 catalog checks without ROS, robots, or recording."""
from __future__ import annotations

import importlib.util
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "robot/recorder/scripts"
BASH = shutil.which("bash")
if not BASH and os.name == "nt":
    candidate = Path("C:/Program Files/Git/bin/bash.exe")
    BASH = str(candidate) if candidate.is_file() else None


def shell_path(path: Path) -> str:
    text = path.resolve().as_posix()
    return "/" + text[0].lower() + text[2:] if os.name == "nt" else text


@unittest.skipUnless(BASH, "Bash is required; no ROS installation is needed")
class RosSetupLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="recorder_ros_")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ros = self.root / "opt/ros"
        self.vendor = self.root / "opt/xr/bot/setup.bash"
        self.launcher = self.root / "recorder/scripts/run_web.sh"
        self.launcher.parent.mkdir(parents=True)
        # Redirect only fixed filesystem roots into an isolated fixture. The
        # selection/source/error-handling logic remains the production script.
        text = (SCRIPTS / "run_web.sh").read_text(encoding="utf-8")
        text = text.replace("/opt/ros", shell_path(self.ros))
        text = text.replace("/opt/xr/bot/setup.bash", shell_path(self.vendor))
        self.launcher.write_text(text, encoding="utf-8", newline="\n")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("VLN_", "ROS_", "BASH_FUNC_"))
                    and key not in {"BASH_ENV", "ENV", "SETUP_ORDER", "ROBOT_OVERLAY"}}

    def setup_file(self, distro, body=None):
        path = self.ros / distro / "setup.bash"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body or f'export ROS_DISTRO={distro}\nexport SETUP_ORDER="${{SETUP_ORDER:-}}/{distro}"\n',
                        encoding="utf-8", newline="\n")
        return shell_path(path)

    def run_launcher(self, env=None, prefix=""):
        # Intercept only the final exec: do not start Python or any ROS node.
        harness = prefix + '''
exec() {
  printf 'dist=%s\norder=%s\noverlay=%s\n' "${ROS_DISTRO:-}" "${SETUP_ORDER:-}" "${ROBOT_OVERLAY:-}"
  printf 'arg=<%s>\n' "$@"
}
source "$1" --robot-id fixture_robot --output '/tmp/recording path'
'''
        return subprocess.run([BASH, "--noprofile", "--norc", "-c", harness,
                               "launcher-test", shell_path(self.launcher)],
                              env={**self.env, **(env or {})}, text=True,
                              capture_output=True, timeout=15)

    def test_single_installation_and_arguments(self):
        self.setup_file("humble")
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dist=humble", result.stdout)
        self.assertIn("arg=</tmp/recording path>", result.stdout)
        self.assertIn("arg=<--robot-id>", result.stdout)
        self.assertIn("arg=</usr/bin/python3>", result.stdout)

    def test_multiple_installations_require_choice(self):
        self.setup_file("humble")
        self.setup_file("jazzy")
        result = self.run_launcher()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("multiple ROS distributions", result.stderr)
        self.assertNotIn("arg=<", result.stdout)

    def test_ros_distro_selects_existing_environment(self):
        self.setup_file("humble")
        self.setup_file("jazzy")
        result = self.run_launcher({"ROS_DISTRO": "humble"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("order=/humble", result.stdout)

    def test_explicit_setup_takes_precedence(self):
        self.setup_file("humble")
        explicit = self.setup_file("jazzy")
        result = self.run_launcher({"ROS_DISTRO": "humble", "VLN_ROS_SETUP": explicit})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("order=/jazzy", result.stdout)

    def test_missing_explicit_setup_does_not_fall_back(self):
        self.setup_file("humble")
        result = self.run_launcher({"VLN_ROS_SETUP": "/not/a/real/setup.bash"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("absolute, readable file", result.stderr)

    def test_failed_source_aborts_before_later_commands(self):
        self.setup_file("humble", "false\nexport SETUP_ORDER=should_not_reach\n")
        result = self.run_launcher()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("setup failed", result.stderr)
        self.assertNotIn("arg=<", result.stdout)

    def test_ros_setup_can_reference_unset_variables(self):
        self.setup_file("humble", 'export UNSET_COMPAT="$UNSET_ROS_VALUE"\nexport ROS_DISTRO=humble\n')
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_setup_disabling_errexit_does_not_hide_a_source_error(self):
        self.setup_file("humble", "set +e\nfalse\n")
        result = self.run_launcher()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("setup failed", result.stderr)
        self.assertNotIn("arg=<", result.stdout)

    def test_custom_overlay_and_none(self):
        self.setup_file("humble")
        self.vendor.parent.mkdir(parents=True)
        self.vendor.write_text("export ROBOT_OVERLAY=vendor_default\n", encoding="utf-8")
        custom = self.root / "custom setup.bash"
        custom.write_text("export ROBOT_OVERLAY=custom\n", encoding="utf-8")
        result = self.run_launcher({"VLN_ROBOT_SETUP": shell_path(custom)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("overlay=custom", result.stdout)
        disabled = self.run_launcher({"VLN_ROBOT_SETUP": "none"})
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertIn("overlay=\n", disabled.stdout)
        default = self.run_launcher()
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertIn("overlay=vendor_default", default.stdout)

    def test_explicit_missing_or_failed_overlay_is_an_error(self):
        self.setup_file("humble")
        result = self.run_launcher({"VLN_ROBOT_SETUP": "/not/a/real/overlay"})
        self.assertNotEqual(result.returncode, 0)
        self.vendor.parent.mkdir(parents=True)
        self.vendor.write_text("false\n", encoding="utf-8")
        result = self.run_launcher({"VLN_ROBOT_SETUP": shell_path(self.vendor)})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("setup failed", result.stderr)

    def test_preconfigured_custom_ros_is_preserved(self):
        result = self.run_launcher({"ROS_DISTRO": "vendor_ros"}, "ros2() { :; }\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dist=vendor_ros", result.stdout)

    def test_invalid_distro_is_rejected(self):
        result = self.run_launcher({"ROS_DISTRO": "../../arbitrary"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid ROS_DISTRO", result.stderr)

    def test_runtime_check_accepts_streamed_script_and_preserves_resolved_paths(self):
        setup = self.setup_file("humble", 'export ROS_DISTRO=humble\necho setup-diagnostic\n')
        program = '''exec() { printf 'arg=<%s>\n' "$@"; exit 0; }\n''' + self.launcher.read_text(encoding="utf-8")
        result = subprocess.run([BASH, "--noprofile", "--norc", "-s", "--", "--check-runtime", "mcap"],
                                input=program, env=self.env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"arg=<{setup}>", result.stdout)
        self.assertIn("arg=<none>", result.stdout)
        self.assertIn("arg=<mcap>", result.stdout)
        self.assertIn("setup-diagnostic", result.stderr)
        self.assertNotIn("setup-diagnostic", result.stdout)
        self.assertNotIn("web_recorder.py", result.stdout)

    def test_runtime_check_rejects_unsupported_storage_before_setup(self):
        result = subprocess.run([BASH, "--noprofile", "--norc", "-s", "--", "--check-runtime", "unknown"],
                                input=self.launcher.read_text(encoding="utf-8"), env=self.env,
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Usage:", result.stderr)


class RuntimeProbeTests(unittest.TestCase):
    def setUp(self):
        text = (SCRIPTS / "run_web.sh").read_text(encoding="utf-8")
        self.program = compile(text.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0], "runtime_probe", "exec")
        self.modules = {name: types.ModuleType(name) for name in
                        ("rclpy", "rclpy.type_support", "rosbag2_py", "rosidl_runtime_py",
                         "rosidl_runtime_py.utilities", "std_msgs", "std_msgs.msg",
                         "sensor_msgs", "sensor_msgs.msg")}
        self.modules["std_msgs.msg"].String = object
        self.modules["sensor_msgs.msg"].CompressedImage = object
        self.checked = []
        self.modules["rclpy.type_support"].check_for_type_support = self.checked.append
        self.modules["rosidl_runtime_py.utilities"].get_message = lambda name: name
        self.modules["rosbag2_py"].get_registered_writers = lambda: {"mcap", "sqlite3"}

    def probe(self, storage="mcap", yaml=True, version=(3, 10, 12), ros2=True):
        output, error = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, self.modules), \
                patch.object(sys, "argv", ["-", storage, "/opt/ros/humble/setup.bash", "none"]), \
                patch.object(sys, "version_info", version), \
                patch("os.getuid", return_value=1000, create=True), \
                patch("os.getgid", return_value=1001, create=True), \
                patch("shutil.which", return_value="/opt/ros/humble/bin/ros2" if ros2 else None), \
                patch("importlib.util.find_spec", side_effect=lambda name: None if name == "yaml" and not yaml else object()), \
                patch.dict(os.environ, {"ROS_DISTRO": "humble", "ROS_DOMAIN_ID": "17",
                                        "RMW_IMPLEMENTATION": "rmw_cyclonedds_cpp"}), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            try:
                exec(self.program, {"__name__": "__main__"})
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, output.getvalue(), error.getvalue()

    def test_success_reports_runtime_and_type_support_in_single_json_line(self):
        code, output, error = self.probe()
        self.assertEqual(code, 0, error)
        self.assertEqual(len(output.splitlines()), 1)
        result = json.loads(output)
        self.assertTrue(result["ok"])
        self.assertEqual(result["ros_setup"], "/opt/ros/humble/setup.bash")
        self.assertEqual(result["robot_setup"], "none")
        self.assertEqual(result["ros_domain_id"], "17")
        self.assertEqual(result["rmw_implementation"], "rmw_cyclonedds_cpp")
        self.assertEqual((result["uid"], result["gid"]), (1000, 1001))
        self.assertEqual(result["python_version"], [3, 10, 12])
        self.assertEqual(self.checked, ["std_msgs/msg/String", "sensor_msgs/msg/CompressedImage"])

    def test_missing_yaml_is_reported_without_blocking_dependency_install(self):
        code, output, error = self.probe(yaml=False, storage="sqlite3")
        self.assertEqual(code, 0, error)
        result = json.loads(output)
        self.assertFalse(result["yaml_available"])
        self.assertTrue(result["venv_available"])
        self.assertTrue(result["ensurepip_available"])
        self.assertTrue(result["pip_available"])
        self.assertEqual(result["storage"], "sqlite3")

    def test_missing_storage_plugin_does_not_report_success(self):
        self.modules["rosbag2_py"].get_registered_writers = lambda: {"sqlite3"}
        code, output, error = self.probe()
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertIn("writer is unavailable: mcap", error)

    def test_message_support_errors_are_sanitized(self):
        def fail(_message):
            raise ImportError("private data must not be printed")
        self.modules["rclpy.type_support"].check_for_type_support = fail
        code, output, error = self.probe()
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertIn("ImportError", error)
        self.assertNotIn("private data", error)

    def test_old_python_or_missing_ros2_is_rejected(self):
        for options, message in (({"version": (3, 8, 12)}, "Python 3.10"), ({"ros2": False}, "ros2 executable")):
            code, output, error = self.probe(**options)
            self.assertEqual(code, 1)
            self.assertEqual(output, "")
            self.assertIn(message, error)


class Ex002CatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(SCRIPTS))
        try:
            spec = importlib.util.spec_from_file_location("recorder_catalog_fixture", SCRIPTS / "web_recorder.py")
            cls.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.module)
        finally:
            sys.path.remove(str(SCRIPTS))

    def topics(self, name):
        return {row["topic"]: row for row in self.module.parse_topics(
            (ROOT / "robot/recorder/config" / name).read_text(encoding="utf-8"))}

    def test_head_left_is_required_and_other_ex002_cameras_are_explicit(self):
        rows = self.topics("rec_ex002.conf")
        required = {name for name, row in rows.items() if row["required"]}
        self.assertEqual(required, {"/camera/head_left_eye/image_compressed/h26x"})
        for name in ("/camera/head_left_eye/image_compressed/h26x",
                     "/camera/head_right_eye/image_compressed/h26x",
                     "/camera/head_stereo_eye/depth/compressed",
                     "/camera_chassis_front/depth/image_raw/compressedDepth"):
            self.assertEqual(rows[name]["type"], "sensor_msgs/msg/CompressedImage")
        self.assertNotIn("/camera_head_front/color/image_raw/compressed", rows)
        self.assertNotIn("/camera_chassis_front/depth/image_raw", rows)

    def test_non_camera_collection_scope_is_preserved(self):
        original = self.topics("rec.conf")
        current = self.topics("rec_ex002.conf")
        for name, row in original.items():
            if not name.startswith("/camera"):
                self.assertIn(name, current)
                self.assertEqual(current[name]["type"], row["type"])
        self.assertEqual(current["/trajectory_chunk"]["type"], "auto")
        for topic in ("/camera1/usb_cam1/image_raw/image_compressed",
                      "/camera3/usb_cam3/image_raw/image_compressed"):
            self.assertIn(topic, current)
        for topic in ("/calibration/intrinsic", "/calibration/extrinsic"):
            self.assertEqual(current[topic]["type"], "std_msgs/msg/String")


if __name__ == "__main__":
    unittest.main()
