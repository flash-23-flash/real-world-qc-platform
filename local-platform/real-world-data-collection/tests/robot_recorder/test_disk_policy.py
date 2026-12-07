"""No real ROS processes, network transfers or source deletions in these tests."""
from __future__ import annotations

import json
import io
import shutil
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import recorder_runtime as runtime
import recorder_storage as storage
import web_recorder as web
import test_recorder as fixtures


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.free = 100 * storage.GB
        self.probe = patch.object(storage.shutil, "disk_usage", side_effect=lambda path:
                                 SimpleNamespace(free=self.free, total=500 * storage.GB,
                                                 used=500 * storage.GB - self.free)).start()
        self.guard = storage.StorageGuard(self.root, "robot")

    def tearDown(self):
        patch.stopall()
        self.tmp.cleanup()

    def session(self, name="one", size=100, status="completed"):
        session = self.root / "robot/2026-09-22" / name
        (session / "raw/bag").mkdir(parents=True)
        (session / "raw/bag/data").write_bytes(b"0" * size)
        runtime.atomic_json(session / "episode.json", {"run_id": name, "recording_status": status,
                                                       "instruction": "把瓶子放到桌上"})
        return session

    def test_defaults_decimal_units_and_no_per_run_cap(self):
        value = self.guard.inspect()
        self.assertEqual(value["reserve_bytes"], 20_000_000_000)
        self.assertEqual(value["stop_free_bytes"], 22_000_000_000)
        self.assertEqual(value["resume_free_bytes"], 25_000_000_000)
        self.assertEqual(value["resume_backlog_bytes"], 35_000_000_000)
        self.assertEqual(value["max_session_bytes"], 0)
        self.assertFalse(value["blocked"])

    def test_start_boundary_and_resume_hysteresis(self):
        self.free = 25 * storage.GB
        self.assertFalse(self.guard.inspect(force=True)["blocked"])
        self.free -= 1
        self.assertTrue(self.guard.inspect(force=True)["blocked"])
        self.free = 24 * storage.GB
        self.assertTrue(self.guard.inspect(force=True)["blocked"])
        self.free = 25 * storage.GB
        self.assertFalse(self.guard.inspect(force=True)["blocked"])

    def test_free_space_recovery_alone_does_not_bypass_pending_cleanup(self):
        session = self.session()
        self.free = 23 * storage.GB
        self.assertTrue(self.guard.inspect(force=True)["latched"])
        restored = storage.StorageGuard(self.root, "robot")
        self.free = 100 * storage.GB
        self.assertTrue(restored.inspect(force=True)["blocked"])
        runtime.atomic_json(session / "return_status.json", {"state": "cleaned"})
        self.assertTrue(restored.inspect(force=True)["blocked"], "raw still exists despite cleaned claim")
        (session / "raw/bag/data").unlink()
        self.assertFalse(restored.inspect(force=True)["blocked"])

    def test_source_disappearance_without_cleaned_receipt_stays_blocked(self):
        session = self.session()
        self.guard.trip("disk_low_space")
        (session / "raw/bag/data").unlink()
        self.assertTrue(self.guard.inspect(force=True)["blocked"])

    def test_stop_before_hard_reserve_and_predict_writerate(self):
        self.free = 22 * storage.GB + 1
        self.assertEqual(self.guard.inspect(recording=True)["auto_stop_reason"], "")
        self.free = 22 * storage.GB
        self.assertEqual(self.guard.inspect(recording=True, current_run_id="one")["auto_stop_reason"], "disk_low_space")
        self.free = 24 * storage.GB
        self.assertEqual(self.guard.inspect(recording=True, current_run_id="one", rate_bytes_s=100_000_000)["auto_stop_reason"], "disk_low_space")

    def test_disk_probe_failure_is_fail_closed_and_requests_only_bag_stop(self):
        self.probe.side_effect = OSError("mount unavailable")
        value = self.guard.inspect(recording=True, current_run_id="one")
        self.assertFalse(value["probe_ok"])
        self.assertTrue(value["blocked"])
        self.assertEqual(value["auto_stop_reason"], "disk_probe_failed")

    def test_bad_persisted_latch_is_fail_closed(self):
        self.guard.path.parent.mkdir(parents=True)
        self.guard.path.write_text("{bad", encoding="utf-8")
        guard = storage.StorageGuard(self.root, "robot")
        self.assertTrue(guard.inspect()["blocked"])

    def test_backlog_includes_fresh_active_bytes_not_only_cached_history(self):
        self.session("one", size=123)
        value = self.guard.inspect(recording=True, current_run_id="one", current_bytes=50 * storage.GB)
        self.assertEqual(value["backlog_bytes"], 50 * storage.GB)
        self.assertEqual(value["auto_stop_reason"], "backlog_size_limit")

    def backlog_latch(self):
        """Tiny cap exercises real metadata/payload accounting without big files."""
        self.guard = storage.StorageGuard(self.root, "robot", storage.DiskPolicy(max_backlog_bytes=1000))
        session = self.session(size=1000)
        value = self.guard.inspect(force=True)
        self.assertTrue(value["blocked"])
        self.assertEqual(self.guard.latch["reason"], "backlog_size_limit")
        return session

    def test_backlog_low_water_boundary_persisted_and_raw_preserved(self):
        session = self.backlog_latch()
        payload = session / "raw/bag/data"
        payload.write_bytes(b"0" * 701)
        self.assertTrue(self.guard.inspect(force=True)["blocked"])
        self.guard = storage.StorageGuard(self.root, "robot", self.guard.policy)
        payload.write_bytes(b"0" * 700)
        value = self.guard.inspect(force=True)
        self.assertFalse(value["blocked"])
        self.assertFalse(value["latched"])
        self.assertEqual(value["resume_backlog_bytes"], 700)
        self.assertEqual(value["auto_stop_reason"], "")
        self.assertEqual(payload.read_bytes(), b"0" * 700)
        self.assertFalse((session / "return_status.json").exists())
        self.assertFalse(json.loads(self.guard.path.read_text())["latched"])

    def test_backlog_lock_does_not_clear_during_recording(self):
        session = self.backlog_latch()
        (session / "raw/bag/data").write_bytes(b"0" * 700)
        self.assertTrue(self.guard.inspect(force=True, recording=True)["latched"])
        self.assertFalse(self.guard.inspect(force=True)["latched"])

    def test_backlog_low_water_rejects_unreadable_or_missing_metadata(self):
        session = self.backlog_latch()
        (session / "raw/bag/data").write_bytes(b"0" * 100)
        episode = session / "episode.json"
        original = episode.read_bytes()
        episode.write_text("{bad", encoding="utf-8")
        self.assertTrue(self.guard.inspect(force=True)["blocked"])
        episode.unlink()
        self.assertTrue(self.guard.inspect(force=True)["blocked"], "pending metadata missing is not recovery")
        episode.write_bytes(original)
        self.assertFalse(self.guard.inspect(force=True)["blocked"])

    def test_backlog_low_water_rejects_latch_load_error(self):
        session = self.backlog_latch()
        (session / "raw/bag/data").write_bytes(b"0" * 100)
        self.guard.load_error = "cannot persist guard"
        value = self.guard.inspect(force=True)
        self.assertTrue(value["blocked"])
        self.assertTrue(value["latched"])

    def test_backlog_low_water_still_requires_free_space_and_escalates_disk_lock(self):
        session = self.backlog_latch()
        (session / "raw/bag/data").write_bytes(b"0" * 100)
        self.free = 25 * storage.GB - 1
        self.assertTrue(self.guard.inspect(force=True)["blocked"])
        self.assertEqual(self.guard.latch["reason"], "disk_low_space")
        self.free = 25 * storage.GB
        self.assertTrue(self.guard.inspect(force=True)["blocked"], "disk lock still needs safe cleanup")
        runtime.atomic_json(session / "return_status.json", {"state": "cleaned"})
        (session / "raw/bag/data").unlink()
        self.assertFalse(self.guard.inspect(force=True)["blocked"])

    def test_disk_or_unknown_lock_cannot_be_downgraded_by_backlog_check(self):
        session = self.session(size=1000)
        payload = session / "raw/bag/data"
        for reason in ("disk_low_space", "disk_probe_failed", "unknown", "", None):
            with self.subTest(reason=reason):
                self.guard = storage.StorageGuard(self.root, "robot", storage.DiskPolicy(max_backlog_bytes=1000))
                self.guard.trip(reason)
                payload.write_bytes(b"0" * 1000)
                self.assertTrue(self.guard.inspect(force=True)["blocked"])
                self.assertEqual(self.guard.latch["reason"], reason)
                payload.write_bytes(b"0" * 100)
                self.assertTrue(self.guard.inspect(force=True)["blocked"])
                self.assertEqual(self.guard.latch["reason"], reason)

    def test_backlog_recovery_persist_failure_is_fail_closed(self):
        session = self.backlog_latch()
        (session / "raw/bag/data").write_bytes(b"0" * 700)
        with patch.object(storage, "atomic_json", side_effect=OSError("read-only")):
            value = self.guard.inspect(force=True)
        self.assertTrue(value["blocked"])
        self.assertTrue(value["latched"])
        self.assertTrue(json.loads(self.guard.path.read_text())["latched"])

    def test_recovered_backlog_does_not_bypass_pending_task_result(self):
        session = self.backlog_latch()
        (session / "raw/bag/data").write_bytes(b"0" * 700)
        runtime.atomic_json(session / "episode.json", {"run_id": "one", "recording_status": "awaiting_result"})
        value = self.guard.inspect(force=True)
        self.assertFalse(value["latched"])
        self.assertTrue(value["blocked"])
        self.assertIn("任务结果", value["blocked_reason"])

    def test_backlog_lock_warning_explains_low_water_and_keeps_receipt_gate(self):
        self.backlog_latch()
        message = self.guard.inspect(force=True)["blocked_reason"]
        self.assertIn("积压", message)
        self.assertIn("手动开始", message)
        self.assertIn("CPFS 校验", message)

    def test_history_preserves_unicode_and_worker_progress(self):
        session = self.session()
        runtime.atomic_json(session / "return_status.json", {"state": "uploading", "uploaded_bytes": 42, "total_bytes": 100})
        row = self.guard.history(force=True)[0]
        self.assertEqual(row["instruction"], "把瓶子放到桌上")
        self.assertEqual(row["return_status"]["uploaded_bytes"], 42)
        self.assertEqual(row["raw_bytes"], 100)


class NewLifecycleTests(fixtures.LifecycleTests):
    """Inherited existing lifecycle checks plus capacity/result integration."""
    def test_no_step_click_required_and_explicit_result_persisted(self):
        self.start()
        result = self.app.stop_record(task_result="partial", result_reason="抓取完成，导航未到达")
        self.assertEqual(result["phase"], "done")
        self.assertEqual(self.app.episode["task_result"], "partial")
        self.assertFalse(self.app.episode["task_success"])
        self.assertEqual(json.loads((self.app.session / "LOCAL_READY").read_text())["return_contract"], "vln-raw-first-1")

    def test_steps_optional(self):
        self.app.state["phase"] = "verified"
        self.assertEqual(self.app.start_record(instruction="拍摄房间", steps=[])["phase"], "recording")
        self.assertEqual(self.app.stop_record(task_result="success")["phase"], "done")

    def test_non_success_reason_required_no_stop_side_effect(self):
        self.start()
        for value in ["failure", "partial", "unknown"]:
            with self.assertRaises(RuntimeError):
                self.app.stop_record(task_result=value)
        self.assertEqual(self.processes[0].signals, [])

    def test_low_space_refuses_start_without_spawn(self):
        self.app.state["phase"] = "verified"
        with patch.object(storage.shutil, "disk_usage", return_value=SimpleNamespace(free=24*storage.GB, total=500*storage.GB, used=476*storage.GB)):
            with self.assertRaises(RuntimeError):
                self.app.start_record(instruction="不能开始", steps=[])
        self.spawn.assert_not_called()

    def test_auto_close_waits_for_result_and_does_not_ready_or_restart(self):
        self.start()
        self.app.storage_guard.trip("disk_low_space", self.app.state["run_id"])
        value = self.app._finish("protected", stop_reason="disk_low_space")
        self.assertEqual(value["phase"], "awaiting_result")
        self.assertTrue(value["pending_result"])
        self.assertIsNone(self.app.episode["task_success"])
        self.assertFalse((self.app.session / "LOCAL_READY").exists())
        self.assertEqual(self.processes[0].signals, [signal.SIGINT])
        with self.assertRaises(RuntimeError):
            self.app.start_verify()
        ended_at = self.app.episode["ended_at"]
        value = self.app.stop_record(task_result="failure", result_reason="空间保护提前结束")
        self.assertEqual(value["phase"], "done")
        self.assertEqual(self.app.episode["ended_at"], ended_at)
        self.assertEqual(self.app.episode["termination_reason"], "disk_low_space")
        self.assertEqual(self.processes[0].signals, [signal.SIGINT])
        self.assertEqual(len(self.processes), 1)
        self.assertTrue((self.app.session / "LOCAL_READY").exists())

    def test_restart_recovers_pending_result_without_new_recorder(self):
        self.start()
        self.app._finish("protected", stop_reason="disk_low_space")
        self.app.shutdown()
        self.app = web.RecorderApp(self.config, self.root / "recordings", self.root, self.root / "missing.json")
        self.assertEqual(self.app.snapshot()["phase"], "awaiting_result")
        self.app.stop_record(task_result="unknown", result_reason="操作者暂时无法判断")
        self.assertEqual(self.app.state["phase"], "done")
        self.assertEqual(len(self.processes), 1)

    def test_all_topics_uses_rosbag_a_and_no_explicit_topic_list(self):
        self.app.all_topics = True
        self.start()
        command = self.spawn.call_args.args[0]
        self.assertEqual(command[-1], "-a")
        self.assertNotIn("/head", command)

    def test_questionmark_only_instruction_not_silently_recorded(self):
        self.app.state["phase"] = "verified"
        with self.assertRaises(RuntimeError):
            self.app.start_record(instruction="?????????", steps=[])
        self.assertEqual(self.app.state["instruction"], "")
        self.assertTrue(self.app.state["instruction_warning"])
        self.spawn.assert_not_called()

    def test_current_size_duration_and_history_not_decoding_bag(self):
        self.start()
        value = self.app._storage_telemetry(force=True)
        self.assertGreater(value["recording"]["bytes"], 0)
        self.assertTrue(value["recording"]["active"])
        self.assertGreaterEqual(value["recording"]["duration_s"], 0)
        self.assertEqual(self.app.history()["sessions"][0]["run_id"], self.app.state["run_id"])

    def test_submitted_result_cannot_be_changed(self):
        self.start()
        self.app.stop_record(task_result="success")
        original = (self.app.session / "episode.json").read_bytes()
        with self.assertRaises(RuntimeError):
            self.app.stop_record(task_result="failure", result_reason="changed")
        self.assertEqual(original, (self.app.session / "episode.json").read_bytes())

    def test_live_storage_monitor_stops_only_owned_bag_and_never_restarts(self):
        self.start()
        with patch.object(storage.shutil, "disk_usage", return_value=SimpleNamespace(free=21*storage.GB, total=500*storage.GB, used=479*storage.GB)):
            self.app.start_monitor()
            deadline = web.time.monotonic() + 4
            while self.app.state["phase"] in {"recording", "stopping"} and web.time.monotonic() < deadline:
                self.app.monitor_stop.wait(0.02)
            self.assertEqual(self.app.state["phase"], "awaiting_result")
        self.assertEqual(self.processes[0].signals, [signal.SIGINT])
        self.assertEqual(len(self.processes), 1)
        self.assertIsNone(self.app.record_proc)
        self.assertFalse((self.app.session / "LOCAL_READY").exists())


class InstructionAndResultTests(unittest.TestCase):
    def test_real_utf8_not_rewritten(self):
        self.assertEqual(web.clean_instruction("请拿起蓝色水杯，然后走到门口"), ("请拿起蓝色水杯，然后走到门口", ""))
        self.assertEqual(web.clean_instruction("这是杯子吗？")[0], "这是杯子吗？")

    def test_result_conflict_rejected(self):
        with self.assertRaises(RuntimeError):
            web.validate_result(True, "failure", "failed")

    def test_policy_invalid_threshold_order_rejected(self):
        with self.assertRaises(ValueError):
            storage.DiskPolicy(stop_free_bytes=19 * storage.GB)


class BoundaryTests(unittest.TestCase):
    def test_mutation_rejects_cross_origin_and_plain_form(self):
        for headers in [{"Content-Type": "text/plain", "Host": "127.0.0.1:8081"},
                        {"Content-Type": "application/json", "Host": "127.0.0.1:8081", "Origin": "https://untrusted.invalid"}]:
            handler = web.Handler.__new__(web.Handler)
            handler.path = "/api/verify"
            handler.headers = headers
            handler._json = MagicMock()
            with patch.object(web, "APP") as app:
                app.snapshot.return_value = {}
                handler.do_POST()
                app.start_verify.assert_not_called()
                self.assertEqual(handler._json.call_args.args[0], 400)

    def test_mutation_accepts_json_same_origin_with_tunnel_port(self):
        handler = web.Handler.__new__(web.Handler)
        handler.path = "/api/verify"
        handler.headers = {"Content-Type": "application/json; charset=UTF-8", "Host": "127.0.0.1:18081", "Origin": "http://127.0.0.1:18081"}
        handler._json = MagicMock()
        with patch.object(web, "APP") as app:
            handler.do_POST()
            app.start_verify.assert_called_once()
            self.assertEqual(handler._json.call_args.args[0], 200)

    def test_json_request_bounded_and_object_only(self):
        handler = web.Handler.__new__(web.Handler)
        handler.headers = {"Content-Length": str(129 * 1024)}
        handler.rfile = io.BytesIO(b"{}")
        with self.assertRaises(RuntimeError):
            handler._read_json()
        handler.headers = {"Content-Length": "2"}
        handler.rfile = io.BytesIO(b"[]")
        with self.assertRaises(RuntimeError):
            handler._read_json()

    def test_signal_requires_owned_process_group(self):
        proc = MagicMock(pid=1234)
        proc.poll.return_value = None
        with patch.object(runtime.os, "name", "posix"), \
             patch.object(runtime.os, "getpgid", create=True, return_value=55), \
             patch.object(runtime.os, "killpg", create=True) as kill:
            with self.assertRaises(RuntimeError):
                runtime.signal_process(proc, signal.SIGINT)
            kill.assert_not_called()
        with patch.object(runtime.os, "name", "posix"), \
             patch.object(runtime.os, "getpgid", create=True, return_value=1234), \
             patch.object(runtime.os, "killpg", create=True) as kill:
            runtime.signal_process(proc, signal.SIGINT)
            kill.assert_called_once_with(1234, signal.SIGINT)

    def test_session_lease_excludes_second_owner_until_release(self):
        with tempfile.TemporaryDirectory() as directory:
            first, second = runtime.SessionLease(Path(directory)), runtime.SessionLease(Path(directory))
            first.acquire()
            try:
                with self.assertRaises(OSError):
                    second.acquire()
            finally:
                first.release()
            second.acquire()
            second.release()
            self.assertTrue((Path(directory) / ".session.lock").exists())


if __name__ == "__main__":
    unittest.main()
