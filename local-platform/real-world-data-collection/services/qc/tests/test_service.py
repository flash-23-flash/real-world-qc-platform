"""Exercise the installed QC services on loopback with a temporary ROS 2 recording."""
from contextlib import ExitStack
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest


SERVICE = Path(__file__).resolve().parents[1]
SID = "synthetic_ex002"


def recording(raw):
    from mcap.writer import CompressionType, Writer
    from mcap_ros2._dynamic import serialize_dynamic

    session = raw / "raw" / "ex002_sample" / "2026-01-01" / SID
    bag = session / "raw" / "bag"
    bag.mkdir(parents=True)
    (session / "episode.json").write_text(json.dumps({
        "run_id": SID, "robot_id": "ex002_sample", "recording_status": "completed",
        "started_at": "2026-01-01T10:00:00+08:00",
    }), encoding="utf-8")
    definition = "string data\n"
    name = "std_msgs/msg/String"
    encode = serialize_dynamic(name, definition)[name]
    with (bag / "bag_0.mcap").open("wb") as stream:
        writer = Writer(stream, compression=CompressionType.NONE)
        writer.start(profile="ros2")
        schema = writer.register_schema(name, "ros2msg", definition.encode())
        channel = writer.register_channel("/smoke", "cdr", schema)
        for second in (1, 2):
            stamp = second * 1_000_000_000
            writer.add_message(channel, stamp, encode({"data": f"sample-{second}"}), stamp)
        writer.finish()


def raw_signature(root):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def local_ports():
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(4)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]


def stop(proc):
    if proc.poll() is None:
        if os.name == "nt":
            # A Windows venv can use a launcher process above its interpreter.
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            proc.wait(timeout=10)
            return
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@unittest.skipUnless(sys.platform.startswith("linux") or os.name == "nt", "QC local services target Linux and Windows")
class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.raw = self.tmp / "recordings"
        self.state = self.tmp / "state"
        recording(self.raw)
        self.signature = raw_signature(self.raw)
        self.api, self.web, self.analytics, self.replay = local_ports()
        # Start with a clean environment. Recorder inventories, publication
        # credentials and existing host service configuration are out of scope.
        keys = ("PATH", "LD_LIBRARY_PATH", "LANG", "SystemRoot", "ComSpec", "PATHEXT")
        self.env = {key: os.environ[key] for key in keys if key in os.environ}
        self.env.update(HOME=str(self.tmp), TMPDIR=str(self.tmp), TMP=str(self.tmp), TEMP=str(self.tmp),
                        USERPROFILE=str(self.tmp), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
                        VLN_RECORDINGS_ROOT=str(self.raw), VLN_QC_STATE_DIR=str(self.state),
                        VLN_QC_API_PORT=str(self.api), VLN_QC_WEB_PORT=str(self.web),
                        VLN_QC_STATS_PORT=str(self.analytics))
        self.procs = {}

    def start(self, role, args=None):
        log = self.tmp / f"{role}.log"
        with log.open("wb") as stream:
            proc = subprocess.Popen([sys.executable, *(args or [str(SERVICE / "run.py"), role])],
                                    env=self.env, cwd=self.tmp, stdout=stream, stderr=subprocess.STDOUT)
        self.stack.callback(stop, proc)
        self.procs[role] = (proc, log)

    def wait_for(self, read, label):
        end = time.monotonic() + 30
        last = None
        while time.monotonic() < end:
            for role, (proc, log) in self.procs.items():
                if proc.poll() is not None:
                    self.fail(f"{role} exited {proc.returncode}\n{log.read_text(encoding='utf-8', errors='replace')[-3000:]}")
            try:
                value = read()
                if value:
                    return value
            except (OSError, ValueError, http.client.HTTPException) as exc:
                last = str(exc)
            time.sleep(0.15)
        logs = {role: log.read_text(encoding="utf-8", errors="replace")[-700:] for role, (_, log) in self.procs.items()}
        self.fail(f"timed out waiting for {label}: {last}; component logs: {logs}")

    def get(self, port, path):
        def request():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                conn.request("GET", path)
                response = conn.getresponse()
                data = response.read().decode("utf-8")
                if response.status != 200:
                    raise ValueError(f"HTTP {response.status}: {data[:300]}")
                return data
            finally:
                conn.close()
        return self.wait_for(request, path)

    def test_recording_index_review_gateways_and_worker(self):
        self.start("indexer")
        self.wait_for(lambda: list((self.state / "cache").glob("*.sqlite3"))
                      and '"status": "ready"' in (self.tmp / "indexer.log").read_text(encoding="utf-8"), "completed index")
        # Exercise the one-shot invocation documented for operators, against an existing index.
        subprocess.run([sys.executable, str(SERVICE / "maintenance" / "warm_indexes.py"),
                        "--root", str(self.raw), "--cache", str(self.state / "cache")],
                       check=True, env=self.env, cwd=self.tmp, timeout=20)

        self.start("api")
        health = json.loads(self.get(self.api, "/api/timeline/health"))
        self.assertTrue(health["read_only"] and health["qc_enabled"])
        self.start("worker")
        heartbeat = self.state / "quality" / "conversion_status.json"
        self.assertEqual(self.wait_for(lambda: json.loads(heartbeat.read_text(encoding="utf-8")), "worker heartbeat")["state"], "running")
        self.start("web")
        self.start("analytics")
        self.start("readonly", [str(SERVICE / "backend" / "timeline_server.py"),
                                "--root", str(self.raw), "--cache", str(self.state / "cache"),
                                "--static", str(SERVICE / "web" / "replay"),
                                "--entry", "data.html", "--port", str(self.replay)])

        self.assertIn("qc_platform.js", self.get(self.web, "/"))
        timeline_js = self.get(self.web, "/timeline.js")
        for feature in ("isEx002Recording", "defaultCameraTopics", "head_stereo_eye", "wrist('left')", "wrist('right')"):
            self.assertIn(feature, timeline_js)
        self.assertIn("qc_analytics.js", self.get(self.analytics, "/"))
        self.assertIn("timeline.js", self.get(self.replay, "/"))
        replay_health = json.loads(self.get(self.replay, "/api/timeline/health"))
        self.assertTrue(replay_health["read_only"])
        self.assertFalse(replay_health["qc_enabled"] or replay_health["annotations_enabled"])

        sessions = json.loads(self.get(self.web, "/api/timeline/sessions"))["sessions"]
        self.assertEqual([(s["id"], s["status"]) for s in sessions], [(SID, "ready")])
        info = json.loads(self.get(self.web, f"/api/timeline/{SID}/info"))
        self.assertEqual(info["message_count"], 2)
        self.assertEqual(info["topics"][0]["topic"], "/smoke")
        topic_id = info["topics"][0]["id"]
        snapshot = json.loads(self.get(self.web, f"/api/timeline/{SID}/snapshot?t=1&topics={topic_id}"))
        self.assertEqual(snapshot["samples"][0]["payload"]["data"], "sample-2")
        profile = json.loads(self.get(self.api, "/api/timeline/qc/profile"))["profile"]["shared_tag_schema"]
        self.assertEqual(len(set(profile["dimensions"])), 14)
        self.assertIn("EX002", profile["options"]["robot_type"])
        self.assertIn("制造工厂", profile["scenes"]["工业制造场景"])
        stats = json.loads(self.get(self.analytics, "/api/qc/analytics"))
        self.assertEqual(stats["summary"]["records"], 1)
        self.assertEqual(raw_signature(self.raw), self.signature)


if __name__ == "__main__":
    unittest.main()
