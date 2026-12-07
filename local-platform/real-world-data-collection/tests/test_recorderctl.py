"""Safety and state-transition regressions for the host recorder controller."""
from contextlib import redirect_stdout
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import recorderctl as ctl


CONFIG = {
    "robot_id": "613", "mode": "dedicated", "container": "vln-recorder-613",
    "pipeline_root": "/home/robot/flash/auto_pipeline",
    "profile_path": "/home/robot/flash/auto_pipeline/robot_profile.json",
    "output_root": "/home/robot/flash/recordings_auto", "launcher": "/home/robot/flash/record",
    "base_url": "http://PRIVATE_NETWORK_HOST:8081",
    "expected_labels": {"com.x2robot.vln.owner": "flash-recorder-20261013"},
}
STATUS = {
    "robot_id": "613", "output_root": CONFIG["output_root"], "phase": "idle", "error": "",
    "recording": {"active": False},
    "disk": {"probe_ok": True, "blocked": False, "available_bytes": 50 * 1024 ** 3},
    "return_worker": {"enabled": True, "running": True, "error": ""},
}
PROCESS = {"pid": 42, "start_time": "1000", "argv": [], "state": "S"}


class ControllerTest(unittest.TestCase):
    def controller(self, shared=False, web=True):
        config = copy.deepcopy(CONFIG)
        if shared:
            config.update(mode="shared", container="ex001_turing-localization-1")
        obj = ctl.Controller(config)
        obj.status = Mock(return_value=copy.deepcopy(STATUS))
        obj.inspect = Mock(return_value={"Id": "exact-inspected-id", "State": {"Running": True}})
        obj.preflight = Mock()
        obj.safe_scan = Mock(return_value={"web": [PROCESS] if web else [], "other_web": [], "bag": []})
        obj.launch = Mock(return_value=0)
        obj.wait_ready = Mock(return_value=0)
        obj.run = Mock(return_value="")
        return obj

    def test_busy_phase_and_active_recording_never_operate(self):
        for phase in ctl.BUSY | {"idle"}:
            with self.subTest(phase=phase):
                obj = self.controller()
                obj.status.return_value.update(phase=phase, recording={"active": phase == "idle"})
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(obj.operate("restart"), 2)
                obj.inspect.assert_not_called()
                obj.launch.assert_not_called()
                obj.run.assert_not_called()

    def test_race_to_recording_between_checks_refuses_restart(self):
        obj = self.controller()
        recording = {**STATUS, "phase": "recording", "recording": {"active": True}}
        obj.status.side_effect = [STATUS, recording]
        with self.assertRaisesRegex(ctl.OperationError, "busy"):
            obj.operate("restart")
        obj.run.assert_not_called()

    def test_api_unknown_but_process_exists_never_kills_or_duplicates(self):
        obj = self.controller()
        obj.status.side_effect = ctl.StatusUnavailable("timeout")
        for action in ("start", "restart"):
            with self.assertRaisesRegex(ctl.OperationError, "API state is unknown"):
                obj.operate(action)
        obj.run.assert_not_called()
        obj.launch.assert_not_called()

    def test_no_web_process_allows_start_after_service_failure(self):
        obj = self.controller(web=False)
        obj.status.side_effect = ctl.StatusUnavailable("connection refused")
        self.assertEqual(obj.operate("restart"), 0)
        obj.launch.assert_called_once()
        obj.run.assert_not_called()

    def test_shared_restart_signals_exact_process_not_container(self):
        obj = self.controller(shared=True)
        obj.processes = Mock(side_effect=[{"signalled": 42}, {"alive": False}])
        self.assertEqual(obj.operate("restart"), 0)
        self.assertEqual(obj.processes.call_args_list[0].args, ("stop", PROCESS))
        obj.run.assert_not_called()
        obj.launch.assert_called_once()

    def test_dedicated_restart_uses_verified_container_id(self):
        obj = self.controller()
        self.assertEqual(obj.operate("restart"), 0)
        self.assertEqual(obj.run.call_args.args[0], ["docker", "restart", "--time", "60", "exact-inspected-id"])
        obj.launch.assert_not_called()

    def test_missing_startup_files_prevent_stop(self):
        obj = self.controller()
        obj.preflight.side_effect = ctl.OperationError("missing task")
        with self.assertRaisesRegex(ctl.OperationError, "missing task"):
            obj.operate("restart")
        obj.run.assert_not_called()

    def test_unknown_phase_fails_closed(self):
        obj = self.controller()
        obj.status.return_value["phase"] = "future-new-state"
        with self.assertRaisesRegex(ctl.OperationError, "unknown"):
            obj.operate("restart")
        obj.run.assert_not_called()

    def test_identity_mismatch_is_not_a_recoverable_connection_failure(self):
        obj = self.controller()
        obj.status.side_effect = ctl.OperationError("API robot_id mismatch")
        with self.assertRaisesRegex(ctl.OperationError, "robot_id"):
            obj.operate("start")
        obj.inspect.assert_not_called()

    def test_wrong_dedicated_labels_or_entrypoint_refuse(self):
        config = ctl.checked_config(CONFIG)
        good = {"Name": "/vln-recorder-613", "Config": {
            "Labels": CONFIG["expected_labels"], "Entrypoint": ["/usr/bin/python3"],
            "Cmd": [CONFIG["pipeline_root"] + "/run_recorder_foreground.py", "--profile", CONFIG["profile_path"]],
        }}
        for field, bad in (("Labels", {}), ("Cmd", ["some-other-app"]), ("Entrypoint", ["/bin/bash"])):
            with self.subTest(field=field):
                info = copy.deepcopy(good)
                info["Config"][field] = bad
                obj = ctl.Controller(config)
                obj.run = Mock(return_value=json.dumps([info]))
                with self.assertRaises(ctl.OperationError):
                    obj.inspect()

    def test_storage_block_is_reported_separately_from_web(self):
        status = copy.deepcopy(STATUS)
        status["disk"].update(blocked=True, blocked_reason="external disk absent")
        output = io.StringIO()
        with redirect_stdout(output):
            result = ctl.summarize(status)
        self.assertEqual(result, 1)
        self.assertIn("WEB: OK", output.getvalue())
        self.assertIn("DISK: BLOCKED", output.getvalue())
        self.assertIn("external disk absent", output.getvalue())

    def test_orphan_bag_process_blocks_restart(self):
        obj = ctl.Controller(CONFIG)
        obj.processes = Mock(return_value={"web": [], "other_web": [], "bag": [{"pid": 55}]})
        with self.assertRaisesRegex(ctl.OperationError, "rosbag"):
            obj.safe_scan({"State": {"Running": True}})

    def test_missing_disk_returns_web_ok_without_readiness_timeout(self):
        obj = ctl.Controller(CONFIG)
        status = copy.deepcopy(STATUS)
        status["disk"].update(blocked=True, blocked_reason="original external disk is absent")
        status["return_worker"].update(running=False)
        obj.status = Mock(return_value=status)
        with patch("time.sleep") as sleep, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(obj.wait_ready(), 1)
        sleep.assert_not_called()
        self.assertIn("WEB: OK", output.getvalue())
        self.assertIn("DISK: BLOCKED", output.getvalue())

    def test_config_uses_precise_robot_ip_and_rejects_remote_path_or_credentials(self):
        self.assertEqual(ctl.Controller(CONFIG).url, "http://PRIVATE_NETWORK_HOST:8081")
        for url in ("http://user:secret@PRIVATE_NETWORK_HOST:8081", "http://PRIVATE_NETWORK_HOST:8081/api/start",
                    "https://PRIVATE_NETWORK_HOST:8081", "http://example.com:8081"):
            with self.assertRaises(ctl.OperationError):
                ctl.checked_config({**CONFIG, "base_url": url})


class ProcessIdentityTest(unittest.TestCase):
    def run_script(self, directory, request):
        code = ctl.PROCESS_SCRIPT.replace("Path('/proc')", "Path(" + repr(str(directory)) + ")")
        with patch("sys.argv", ["-", json.dumps(request)]), redirect_stdout(io.StringIO()) as output:
            exec(compile(code, "container-process-script", "exec"), {})
        return json.loads(output.getvalue())

    def fake_process(self, directory, robot="613", start="1000", script=None):
        root = directory / "42"
        root.mkdir(exist_ok=True)
        script = script or CONFIG["pipeline_root"] + "/recorder_integrated/scripts/web_recorder.py"
        argv = ["python3", script, "--robot-id", robot]
        (root / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in argv) + b"\0")
        # fields after '(comm)' start with state (field 3), starttime is field 22.
        (root / "stat").write_text("42 (web recorder) " + " ".join(["S"] + ["0"] * 18 + [start]))

    def test_reused_pid_and_wrong_robot_cannot_be_signalled(self):
        with tempfile.TemporaryDirectory() as tmp, patch("os.kill") as kill:
            directory = Path(tmp)
            request = {"action": "stop", "web_script": CONFIG["pipeline_root"]
                       + "/recorder_integrated/scripts/web_recorder.py", "robot_id": "613", "process": PROCESS}
            for robot, start in (("613", "9999"), ("431", "1000")):
                self.fake_process(directory, robot=robot, start=start)
                with self.assertRaisesRegex(RuntimeError, "identity changed"):
                    self.run_script(directory, request)
            kill.assert_not_called()

    def test_exact_identity_only_receives_sigterm(self):
        import signal
        with tempfile.TemporaryDirectory() as tmp, patch("os.kill") as kill:
            directory = Path(tmp)
            self.fake_process(directory)
            request = {"action": "stop", "web_script": CONFIG["pipeline_root"]
                       + "/recorder_integrated/scripts/web_recorder.py", "robot_id": "613", "process": PROCESS}
            self.assertEqual(self.run_script(directory, request), {"signalled": 42})
            kill.assert_called_once_with(42, signal.SIGTERM)

    def test_basename_match_is_not_enough_to_select_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.fake_process(directory, script="/some/other/web_recorder.py")
            result = self.run_script(directory, {"action": "scan", "web_script": CONFIG["pipeline_root"]
                                     + "/recorder_integrated/scripts/web_recorder.py", "robot_id": "613"})
            self.assertEqual(result["web"], [])


if __name__ == "__main__":
    unittest.main()
