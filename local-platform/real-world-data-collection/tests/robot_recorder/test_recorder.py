"""Offline lifecycle/queue contract checks; no ROS, robot or network required."""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import web_recorder as web
import recorder_runtime as runtime
import recorder_storage as storage


MAGIC = b"\x89MCAP0\r\n"


def bag_fixture(bag: Path, storage: str = "mcap") -> None:
    bag.mkdir(parents=True, exist_ok=True)
    filename = "bag_0.mcap" if storage == "mcap" else "bag_0.db3"
    if storage == "mcap":
        (bag / filename).write_bytes(MAGIC + b"fixture" + MAGIC)
    else:
        with closing(sqlite3.connect(bag / filename)) as database:
            database.execute("CREATE TABLE topics(id INTEGER, name TEXT)")
            database.execute("CREATE TABLE messages(id INTEGER, data BLOB)")
            database.commit()
    (bag / "metadata.yaml").write_text(json.dumps({"rosbag2_bagfile_information": {
        "storage_identifier": storage, "relative_file_paths": [filename], "message_count": 1,
        "starting_time": {"nanoseconds_since_epoch": 100}, "duration": {"nanoseconds": 100},
    }}), encoding="utf-8")


class FakeProcess:
    def __init__(self):
        self.pid = 12345
        self.returncode = None
        self.finished = threading.Event()
        self.signals = []
        self.waits = []

    def poll(self):
        return self.returncode

    def finish(self, code=0):
        self.returncode = code
        self.finished.set()

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if not self.finished.wait(timeout):
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.returncode


def stop_fake(proc, sig):
    proc.signals.append(sig)
    proc.finish()


class FakePublisher:
    def __init__(self):
        self.messages = []
        self.node = SimpleNamespace(get_clock=lambda: SimpleNamespace(now=lambda: SimpleNamespace(nanoseconds=123000000)))

    def start(self):
        pass

    def publish(self, topic, message):
        self.messages.append((topic, message))

    def stop(self):
        pass


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config = self.root / "rec.conf"
        self.config.write_text('topics { topic: "/head" type: "sensor_msgs/msg/CompressedImage" }\n'
                               'topics { topic: "/arm/commands" type: "auto" disable_validation: true }', encoding="utf-8")
        self.patchers = [patch.object(web, "load_ros_env", return_value={}),
                         # Exercise lifecycle behavior independently of the
                         # free bytes on the runner's actual /tmp filesystem.
                         # Disk-policy tests supply their own boundary values.
                         patch.object(storage.shutil, "disk_usage", return_value=SimpleNamespace(
                             free=100 * storage.GB, total=500 * storage.GB, used=400 * storage.GB)),
                         patch.dict(os.environ, {"VLN_RECORDING_MOUNT": "", "VLN_RECORDING_FS_UUID": ""}),
                         patch.object(web, "TaskPublisher", FakePublisher),
                         patch.object(web.time, "sleep"), patch.object(web, "signal_process", stop_fake)]
        for p in self.patchers:
            p.start()
        self.app = web.RecorderApp(self.config, self.root / "recordings", self.root, self.root / "missing.json",
                                   robot_id="ex001_robot7")
        self.spawn = patch.object(web.subprocess, "Popen", side_effect=self.make_process).start()
        self.processes = []

    def tearDown(self):
        self.app.shutdown()
        patch.stopall()
        self.temporary.cleanup()

    def make_process(self, command, **kwargs):
        bag_fixture(Path(command[command.index("-o") + 1]), self.app.storage)
        proc = FakeProcess()
        self.processes.append(proc)
        return proc

    def start(self, steps=None):
        self.app.state["phase"] = "verified"
        return self.app.start_record("episode", "pick up and navigate", steps or ["grasp", "navigate"])

    def complete(self):
        while self.app.state["step_index"] < len(self.app.state["steps"]):
            self.app.advance_step()

    def test_manual_verification_and_start_required(self):
        self.assertEqual(self.app.snapshot()["phase"], "idle")
        status = self.app.snapshot()
        self.assertEqual(status["robot_id"], self.app.robot_id)
        self.assertTrue(status["robot_id"])
        self.assertEqual(status["output_root"], str((self.root / "recordings").resolve()))
        self.spawn.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "校验"):
            self.app.start_record(instruction="test", steps=["one"])

    def test_stage_zero_advances_and_is_persisted(self):
        self.start()
        self.assertEqual(self.app.state["step_index"], 0)
        publisher = self.app.task_pub
        self.app.advance_step()
        self.assertEqual(self.app.state["step_index"], 1)
        self.assertIn(("distribute", "grasp1"), publisher.messages)
        events = [json.loads(line) for line in (self.app.session / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([e["stage_index"] for e in events if e["event"] == "stage_end"], [0])
        self.assertEqual([e["stage_index"] for e in events if e["event"] == "stage_start"], [0, 1])
        self.assertTrue(all(e["clock_source"] == "ros" for e in events if e["event"].startswith("stage_")))

    def test_stop_without_explicit_result_rejected_without_sigint(self):
        self.start()
        with self.assertRaises(RuntimeError):
            self.app.stop_record()
        self.assertEqual(self.processes[0].signals, [])
        self.assertFalse((self.app.session / "LOCAL_READY").exists())

    def test_ready_written_only_after_wait_and_metadata_check(self):
        self.start()
        self.complete()
        session = self.app.session
        self.assertEqual(session.parent.parent.name, "ex001_robot7")
        self.assertFalse((session / "LOCAL_READY").exists())
        result = self.app.stop_record(task_result="unknown", result_reason="offline test has no task adjudication")
        self.assertEqual(result["phase"], "done")
        self.assertEqual(result["return_status"]["status"], "queued")
        self.assertEqual(self.processes[0].signals, [signal.SIGINT])
        self.assertIn(25, self.processes[0].waits)
        episode = json.loads((session / "episode.json").read_text(encoding="utf-8"))
        self.assertEqual(episode["recording_status"], "completed")
        self.assertIsNone(episode["task_success"])
        self.assertEqual(episode["storage_id"], "mcap")
        self.assertTrue((session / "LOCAL_READY").exists())
        self.assertFalse((session / "raw_bag.tar").exists())
        self.assertNotEqual(self.spawn.call_args.kwargs["stdout"], subprocess.PIPE)

    def test_explicit_success_label_and_sqlite3(self):
        self.app.storage = "sqlite3"
        self.start(["one"])
        self.complete()
        self.app.stop_record(task_success=True)
        self.assertTrue(self.app.episode["task_success"])
        self.assertEqual(self.app.episode["storage_id"], "sqlite3")

    def test_missing_metadata_never_ready(self):
        self.start(["one"])
        self.complete()
        (self.app.session / "raw/bag/metadata.yaml").unlink()
        result = self.app.stop_record(task_result="success")
        self.assertEqual(result["phase"], "error")
        self.assertFalse((self.app.session / "LOCAL_READY").exists())
        self.assertFalse(self.app.episode["task_success"])

    def test_abort_preserves_bag_with_failed_label(self):
        self.start()
        result = self.app.abort_record()
        self.assertEqual(result["phase"], "aborted")
        self.assertTrue((self.app.session / "raw/bag/metadata.yaml").exists())
        self.assertFalse((self.app.session / "LOCAL_READY").exists())
        self.assertFalse(self.app.episode["task_success"])

    def test_concurrent_stop_is_idempotent(self):
        self.start(["one"])
        self.complete()
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.app.stop_record(task_result="success"))) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertEqual([r["phase"] for r in results], ["done", "done"])
        self.assertEqual(self.processes[0].signals, [signal.SIGINT])

    def test_concurrent_start_and_abort_preserve_lifecycle(self):
        entered, release = threading.Event(), threading.Event()
        original = self.app._publish_task_marks
        def blocked_start():
            entered.set()
            self.assertTrue(release.wait(3))
            original()
        with patch.object(self.app, "_publish_task_marks", blocked_start):
            starter = threading.Thread(target=self.start)
            starter.start()
            self.assertTrue(entered.wait(3))
            stopper = threading.Thread(target=self.app.abort_record)
            stopper.start()
            self.assertEqual(self.app.state["phase"], "starting")
            release.set()
            starter.join(3)
            stopper.join(3)
        self.assertFalse(starter.is_alive() or stopper.is_alive())
        self.assertEqual(self.app.state["phase"], "aborted")
        self.assertEqual(len(self.processes), 1)

    def test_worker_status_is_read_from_file(self):
        self.start(["one"])
        self.complete()
        self.app.stop_record(task_result="success")
        runtime.atomic_json(self.app.session / "return_status.json", {"status": "uploading", "bytes": 42})
        self.assertEqual(self.app.snapshot()["return_status"]["status"], "uploading")

    def test_shutdown_never_deletes_closed_session(self):
        self.start(["one"])
        self.complete()
        self.app.stop_record(task_result="success")
        self.app.shutdown()
        self.assertTrue((self.app.session / "LOCAL_READY").exists())
        self.assertTrue((self.app.session / "raw/bag/bag_0.mcap").exists())

    def test_forced_termination_is_not_a_completed_bag(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("ros2", 25), 0]
        with patch.object(web, "signal_process") as sender:
            with self.assertRaises(RuntimeError):
                self.app._stop_bag_process(proc)
            self.assertEqual([call.args[1] for call in sender.call_args_list], [signal.SIGINT, signal.SIGTERM])


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        mount_environment = patch.dict(os.environ, {"VLN_RECORDING_MOUNT": "", "VLN_RECORDING_FS_UUID": ""})
        mount_environment.start()
        self.addCleanup(mount_environment.stop)

    def test_storage_claim_must_match_file_and_closing_magic(self):
        with tempfile.TemporaryDirectory() as directory:
            bag = Path(directory)
            bag_fixture(bag)
            self.assertEqual(runtime.inspect_bag(bag)["storage_id"], "mcap")
            (bag / "bag_0.mcap").write_bytes(MAGIC + b"unfinished")
            with self.assertRaises(RuntimeError):
                runtime.inspect_bag(bag)
            (bag / "bag_0.mcap").write_bytes(b"SQLite format 3\x00")
            with self.assertRaises(RuntimeError):
                runtime.inspect_bag(bag)

    def test_profile_only_head_is_required_and_comments_ignored(self):
        topics = web.parse_topics(web.DEFAULT_CONFIG.read_text(encoding="utf-8"))
        self.assertEqual([t["topic"] for t in topics if t["required"]],
                         ["/camera_head_front/color/image_raw/compressed"])
        self.assertEqual(web.parse_topics('# topics { topic: "/disabled" type: "auto" }'), [])
        self.assertTrue(any(t["type"] == "auto" for t in topics))

    def test_worker_launcher_restarts_and_reaps_and_uses_env_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "robot_return_worker.py").write_text("# offline test", encoding="utf-8")
            procs = []
            def spawn(*args, **kwargs):
                proc = FakeProcess()
                procs.append(proc)
                return proc
            with patch.object(runtime.subprocess, "Popen", side_effect=spawn) as popen, \
                    patch.object(runtime, "signal_process", stop_fake):
                supervisor = runtime.ReturnWorker(root, root / "output", {"VLN_PIPELINE_PYTHON": "/venv/python"}, poll=0.01)
                supervisor.start()
                supervisor.start()
                self.assertEqual(popen.call_count, 1)
                self.assertEqual(popen.call_args.args[0][0], "/venv/python")
                self.assertNotEqual(popen.call_args.kwargs["stdout"], subprocess.PIPE)
                procs[0].finish(1)
                deadline = time.monotonic() + 2
                while len(procs) < 2 and time.monotonic() < deadline:
                    threading.Event().wait(0.01)
                self.assertEqual(len(procs), 2)
                self.assertTrue(supervisor.snapshot()["running"])
                supervisor.stop()
                self.assertEqual(procs[1].signals, [signal.SIGTERM])
                self.assertIsNone(supervisor.process)

    def test_main_starts_worker_without_recording(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(sys, "argv", ["web_recorder.py", "--output", str(Path(directory) / "recordings"),
                                       "--pipeline-root", str(Path(directory) / "pipeline")]), \
             patch.object(web, "ReturnWorker") as worker, \
             patch.object(web, "ThreadingHTTPServer") as server, \
             patch.object(web, "load_ros_env", return_value={}), \
             patch.object(storage.shutil, "disk_usage", return_value=SimpleNamespace(
                 free=100 * storage.GB, total=500 * storage.GB, used=400 * storage.GB)), \
             patch.object(web.signal, "signal"), patch.object(web.subprocess, "Popen") as popen:
            self.assertEqual(web.main(), 0)
            self.assertEqual(server.call_args.args[0][1], 8081)
            worker.return_value.start.assert_called_once()
            worker.return_value.stop.assert_called_once()
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
