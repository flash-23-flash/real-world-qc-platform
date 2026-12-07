"""Isolated process-identity and safe-control tests; no ROS/systemd required."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("robot_service_control", Path(__file__).resolve().parents[1] / "ops/robot_service_control.py")
control = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(control)


class ServiceControlTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.release = self.root / "release"
        self.release.mkdir()
        (self.release / "launch.sh").write_text("#!/bin/bash\n", encoding="utf-8")
        self.runtime = {"pid": 987654, "start_time": "2345", "release": str(self.release)}
        self.process = {"start_time": "2345", "cmdline": ["python3", str(self.release) + "/recorder_integrated/scripts/web_recorder.py"]}
        self.state = {"unit": "vln-recorder.service", "host": "0.0.0.0", "port": 8081,
                      "robot_id": "431", "output_root": "/data/vln-recordings"}
        self.state_file = self.root / "deployment.json"
        self.state_file.write_text(json.dumps(self.state), encoding="utf-8")
        self.status = {"robot_id": "431", "output_root": "/data/vln-recordings", "return_worker": {"enabled": False}, "phase": "idle"}

    def write_runtime(self, **updates):
        (self.release / "runtime_pid.json").write_text(json.dumps({**self.runtime, **updates}), encoding="utf-8")

    def test_stat_parser_handles_parentheses_spaces_and_start_time(self):
        proc = self.root / "proc" / "42"
        proc.mkdir(parents=True)
        tail = ["S", *("0" for _ in range(18)), "34567", "0"]
        (proc / "stat").write_text("42 (worker (record)) " + " ".join(tail), encoding="utf-8")
        (proc / "cmdline").write_bytes(b"python3\0/opt/vln/launch.py\0")
        self.assertEqual(control.process_info(42, self.root / "proc"), {"start_time": "34567", "cmdline": ["python3", "/opt/vln/launch.py"]})

    def test_zombie_is_not_alive(self):
        proc = self.root / "proc" / "42"
        proc.mkdir(parents=True)
        (proc / "stat").write_text("42 (worker) Z", encoding="utf-8")
        self.assertIsNone(control.process_info(42, self.root / "proc"))

    def test_path_match_requires_component_boundary(self):
        self.assertTrue(control.command_matches([str(self.release) + "/launch.sh"], self.release))
        self.assertTrue(control.command_matches(["--release=" + str(self.release)], self.release))
        self.assertFalse(control.command_matches([str(self.release) + "-other/launch.sh"], self.release))

    def test_stop_missing_state_does_nothing(self):
        with patch.object(control, "process_info") as inspect:
            self.assertEqual(control.runtime_stop(self.release), 0)
            inspect.assert_not_called()

    def test_stop_recycled_pid_and_wrong_command_refused(self):
        self.write_runtime()
        for identity in ({**self.process, "start_time": "9999"}, {**self.process, "cmdline": ["python", "/someone/else.py"]}):
            with self.subTest(identity=identity), patch.object(control, "process_info", return_value=identity), patch.object(os, "pidfd_open", create=True) as opening:
                with self.assertRaises(control.ControlError):
                    control.runtime_stop(self.release)
                opening.assert_not_called()

    def test_stop_only_main_pid_with_term_and_wait(self):
        self.write_runtime()
        with patch.object(control, "process_info", side_effect=[self.process, self.process, None]), patch.object(os, "pidfd_open", return_value=91, create=True) as opening, patch.object(signal, "pidfd_send_signal", create=True) as sending, patch.object(os, "close") as closing:
            self.assertEqual(control.runtime_stop(self.release), 0)
        opening.assert_called_once_with(self.runtime["pid"])
        sending.assert_called_once_with(91, signal.SIGTERM)
        closing.assert_called_once_with(91)

    def test_stop_race_after_pidfd_open_never_signals(self):
        self.write_runtime()
        changed = {**self.process, "start_time": "9999"}
        with patch.object(control, "process_info", side_effect=[self.process, changed]), patch.object(os, "pidfd_open", return_value=91, create=True), patch.object(signal, "pidfd_send_signal", create=True) as sending, patch.object(os, "close"):
            with self.assertRaises(control.ControlError):
                control.runtime_stop(self.release)
            sending.assert_not_called()

    def test_timeout_does_not_escalate_to_kill(self):
        self.write_runtime()
        with patch.object(control, "process_info", return_value=self.process), patch.object(os, "pidfd_open", return_value=91, create=True), patch.object(signal, "pidfd_send_signal", create=True) as sending, patch.object(os, "close"):
            with self.assertRaises(control.ControlError):
                control.runtime_stop(self.release, timeout=0)
            sending.assert_called_once_with(91, signal.SIGTERM)

    def test_run_refuses_existing_same_identity(self):
        self.write_runtime()
        with patch.object(control, "process_info", return_value=self.process), patch.object(os, "execv") as execute:
            with self.assertRaises(control.ControlError):
                control.runtime_run(self.release)
            execute.assert_not_called()

    def test_run_records_own_pid_before_exec(self):
        with patch.object(control, "process_info", return_value=self.process), patch.object(os, "execv") as execute:
            self.assertEqual(control.runtime_run(self.release), 0)
        state = json.loads((self.release / "runtime_pid.json").read_text(encoding="utf-8"))
        self.assertEqual(state["pid"], os.getpid())
        self.assertEqual(state["start_time"], "2345")
        execute.assert_called_once_with("/bin/bash", ["bash", str(self.release / "launch.sh")])

    def test_endpoint_wildcard_and_ipv6(self):
        self.assertEqual(control.endpoint(self.state), "http://127.0.0.1:8081")
        self.assertEqual(control.endpoint({**self.state, "host": "::"}), "http://[::1]:8081")

    def test_state_cannot_control_unrelated_systemd_service(self):
        self.state_file.write_text(json.dumps({**self.state, "unit": "sshd.service"}), encoding="utf-8")
        with self.assertRaises(control.ControlError):
            control.load_service_state(self.state_file)

    def test_busy_or_pending_or_unknown_phase_refused(self):
        for phase in [*control.BUSY_PHASES, "unknown", None]:
            with self.subTest(phase=phase), patch.object(control, "request_json", return_value={**self.status, "phase": phase}):
                with self.assertRaises(control.ControlError):
                    control.require_idle(self.state)
        with patch.object(control, "request_json", return_value={**self.status, "pending_result": True}):
            with self.assertRaises(control.ControlError):
                control.require_idle(self.state)

    def test_dead_http_with_active_service_refused(self):
        with patch.object(control, "request_json", side_effect=ConnectionError), patch.object(control, "systemctl", return_value=subprocess.CompletedProcess([], 0, "active\n", "")):
            with self.assertRaises(control.ControlError):
                control.require_idle(self.state)

    def test_dead_http_with_inactive_service_allowed(self):
        with patch.object(control, "request_json", side_effect=ConnectionError), patch.object(control, "systemctl", return_value=subprocess.CompletedProcess([], 3, "inactive\n", "")):
            control.require_idle(self.state)

    def test_stop_calls_systemctl_only_after_idle_check(self):
        with patch.object(os, "geteuid", return_value=0, create=True), patch.object(control, "request_json", return_value=self.status), patch.object(control, "systemctl", return_value=subprocess.CompletedProcess([], 0)) as service:
            self.assertEqual(control.ctl(self.state_file, "stop"), 0)
            service.assert_called_once_with("stop", "vln-recorder.service")

    def test_non_root_cannot_start_service(self):
        with patch.object(os, "geteuid", return_value=1000, create=True), patch.object(control, "systemctl") as service:
            with self.assertRaises(control.ControlError):
                control.ctl(self.state_file, "start")
            service.assert_not_called()

    def test_verify_only_posts_topic_check_and_polls(self):
        statuses = [self.status, {**self.status, "phase": "verifying"}, {**self.status, "phase": "verified"}]
        with patch.object(control, "request_json", side_effect=statuses) as request, patch.object(control.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(control.verify(self.state), 0)
            self.assertEqual(request.call_args_list[1].args, (self.state, "/api/verify"))
            self.assertEqual(request.call_args_list[1].kwargs, {"method": "POST"})
            self.assertEqual(request.call_count, 3)

    def test_verify_failure_returns_nonzero(self):
        with patch.object(control, "request_json", side_effect=[self.status, {**self.status, "phase": "verify_failed"}]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(control.verify(self.state), 1)

    def test_http_identity_mismatch_refused(self):
        class Response(io.BytesIO):
            pass
        with patch.object(control, "urlopen", return_value=Response(json.dumps({**self.status, "robot_id": "another"}).encode())):
            with self.assertRaises(control.ControlError):
                control.request_json(self.state)


if __name__ == "__main__":
    unittest.main()
