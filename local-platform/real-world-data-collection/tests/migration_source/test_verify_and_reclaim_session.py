"""Only local fixtures and mock transports; no robot or CPFS connections."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from paramiko.file import BufferedFile


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


D = load("migration_driver_test", "verify_and_reclaim_session.py")
V = load("migration_verifier_test", "verify_cpfs_session_copy.py")
RUN = sorted(D.RUNS)[0]


def marker(rows=None, destination=None):
    rows = rows or [dict(path=name, size=1, mtime_ns=1700000000000000000, inode=i + 1,
                        sha256=hashlib.sha256(b"x").hexdigest())
                    for i, name in enumerate(("episode.json", "LOCAL_READY", "raw/bag/metadata.yaml", "raw/bag/data.mcap"))]
    inventory = dict(schema_version=1, run_id=RUN, robot_id="ex001_robot7", date="2026-09-22",
                     source=V.SOURCE + "/" + RUN, files=rows, total_bytes=sum(row["size"] for row in rows))
    return dict(schema_version=1, kind="migration_disk_verification", status="verified", run_id=RUN,
                destination=destination or D.CPFS + "/" + RUN, scope="raw_copy_only", producer_ready=False,
                source_deleted=False, file_count=len(rows), total_bytes=inventory["total_bytes"],
                source_inventory=inventory, source_inventory_sha256=hashlib.sha256(V.canonical(inventory)).hexdigest(),
                current_reverified=True, current_reverified_epoch=time.time(), current_reverified_files=len(rows),
                current_reverified_bytes=inventory["total_bytes"])


class MemoryParamikoFile(BufferedFile):
    """Use Paramiko's real decoding/EOF implementation on a fake byte source."""
    def __init__(self, data, binary=False):
        super().__init__()
        self.incoming = io.BytesIO(data)
        self._set_mode("rb" if binary else "r", -1)
        self.channel = types.SimpleNamespace(recv_exit_status=lambda: 0)

    def _read(self, size):
        return self.incoming.read(size)


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="migration-driver-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = io.StringIO()
        self.redirect = contextlib.redirect_stdout(self.output)
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)

    def args(self, apply=False, verify_only=False):
        return types.SimpleNamespace(run_id=RUN, apply=apply, verify_only=verify_only, audit=self.root / "audit.json")

    def test_verify_only_never_connects_robot_or_needs_password(self):
        args = self.args(verify_only=True)
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(D, "run_cpfs", return_value=marker()), mock.patch.object(D, "run_robot") as robot:
            self.assertEqual(D.execute(args), 0)
        robot.assert_not_called()
        audit = json.loads(args.audit.read_text())
        self.assertEqual(audit["status"], "verified_only")
        self.assertTrue(audit["verification"]["current_reverified"])
        self.assertFalse(audit["source_cleanup_attempted"])

    def test_missing_publication_prevents_robot_action(self):
        args = self.args(apply=True)
        with mock.patch.object(D, "run_cpfs", side_effect=D.DriverError("not published")), mock.patch.object(D, "run_robot") as robot:
            self.assertEqual(D.execute(args), 1)
        robot.assert_not_called()
        audit = json.loads(args.audit.read_text())
        self.assertFalse(audit["cpfs_reverified"])
        self.assertFalse(audit["source_cleanup_attempted"])

    def test_apply_persists_intent_then_failure_is_not_retryable(self):
        args = self.args(apply=True)
        def fail(run, evidence, apply, audit):
            stored = json.loads(args.audit.read_text())
            self.assertTrue(stored["cpfs_reverified"])
            self.assertTrue(stored["source_cleanup_attempted"])
            self.assertEqual(stored["status"], "applying")
            audit["robot"] = dict(stdout=["partial"], stderr=[], returncode=1)
            raise D.DriverError("open source handle")
        with mock.patch.object(D, "run_cpfs", return_value=marker()), mock.patch.object(D, "run_robot", side_effect=fail) as robot:
            self.assertEqual(D.execute(args), 1)
        self.assertEqual(robot.call_count, 1)
        audit = json.loads(args.audit.read_text())
        self.assertEqual(audit["source_cleanup_state"], "partial_or_unknown")
        self.assertFalse(audit["automatic_retry_allowed"])

    def test_default_mode_is_dry_run_and_existing_audit_is_never_overwritten(self):
        args = self.args()
        with mock.patch.object(D, "run_cpfs", return_value=marker()), mock.patch.object(D, "run_robot") as robot:
            self.assertEqual(D.execute(args), 0)
            self.assertIs(robot.call_args.args[2], False)
            before = args.audit.read_bytes()
            with self.assertRaises(FileExistsError): D.execute(args)
            self.assertEqual(args.audit.read_bytes(), before)

    def test_real_paramiko_text_and_binary_line_eof(self):
        for binary in (False, True):
            source = MemoryParamikoFile("中文\nlast\n".encode(), binary)
            self.assertEqual(list(D.channel_lines(source)), ["中文\n", "last\n"])
            self.assertEqual(list(D.channel_lines(source)), [])

    def test_robot_transport_is_guarded_and_secrets_do_not_enter_audit(self):
        capture = {}
        class Client:
            def load_host_keys(self, path): capture["known_hosts"] = path
            def connect(self, host, **values): capture["host"] = host; capture["connect"] = values
            def exec_command(self, command, **values):
                capture["command"] = command
                class Input:
                    channel = types.SimpleNamespace(shutdown_write=lambda: None)
                    def write(self, value): capture["marker"] = json.loads(value)
                    def flush(self): pass
                return Input(), MemoryParamikoFile((json.dumps(dict(event="reclaim_plan", run_id=RUN)) + "\n").encode()), MemoryParamikoFile(b"")
            def close(self): capture["closed"] = True
        audit = {}
        with mock.patch.dict(sys.modules, {"paramiko": types.SimpleNamespace(SSHClient=Client)}), mock.patch.dict(os.environ, {"VLN_ROBOT_PASSWORD": "test-secret-never-log"}):
            D.run_robot(RUN, marker(), False, audit)
        command = shlex.split(capture["command"])
        self.assertEqual(command[:6], ["docker", "exec", "-i", D.CONTAINER, "python3", "-c"])
        self.assertNotIn("--apply", command[7:])
        self.assertIn("279833", command[6])
        self.assertTrue(capture["closed"])
        self.assertFalse(capture["connect"]["allow_agent"])
        self.assertNotIn("test-secret-never-log", json.dumps(audit) + self.output.getvalue())

    def test_cpfs_transport_streams_and_validates_the_returned_marker(self):
        proof = marker()
        capture = {}
        class Process:
            def __init__(self, command, **values):
                capture["command"] = command
                self.stdout = io.StringIO(json.dumps(dict(event="cpfs_reverified", marker=proof)) + "\n")
                self.stderr = io.StringIO("")
            def wait(self, timeout=None): capture["timeout"] = timeout; return 0
            def poll(self): return 0
        audit = {}
        with mock.patch.object(D.subprocess, "Popen", Process):
            self.assertEqual(D.run_cpfs(RUN, audit), proof)
        self.assertIn("new-dev-01", capture["command"])
        self.assertEqual(capture["timeout"], 1800)
        self.assertEqual(audit["cpfs"]["returncode"], 0)

    def test_worker_pid_reuse_running_state_and_wrong_command_are_refused(self):
        command = b"\0".join(value.encode() for value in D.WORKER_COMMAND) + b"\0"
        fields = ["T", "70166"] + ["0"] * 17 + ["279833"]
        value = "70374 (python worker) " + " ".join(fields)
        self.assertEqual(D.validate_worker_snapshot(command, value, D.WORKER_COMMAND)["start_ticks"], 279833)
        for text, argv in ((value.replace("279833", "279834"), command), (value.replace(") T", ") R"), command), (value, b"other\0")):
            with self.assertRaises(RuntimeError): D.validate_worker_snapshot(argv, text, D.WORKER_COMMAND)

    def test_full_cpfs_reread_rejects_extra_file_and_content_corruption(self):
        cpfs = self.root / "cpfs"
        destination = cpfs / RUN
        payloads = {"episode.json": b"{}", "LOCAL_READY": b"{}", "raw/bag/metadata.yaml": b"closed", "raw/bag/data.mcap": b"immutable payload"}
        rows = []
        for i, (name, content) in enumerate(payloads.items()):
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            rows.append(dict(path=name, size=len(content), mtime_ns=path.stat().st_mtime_ns, inode=i + 1, sha256=hashlib.sha256(content).hexdigest()))
        proof = marker(rows, str(destination))
        (destination / "MIGRATION_VERIFIED.json").write_text(json.dumps(proof))
        (destination / "MIGRATION_COPY.json").write_text("{}")
        with mock.patch.object(V, "CPFS", cpfs):
            result = V.verify(RUN)
            self.assertEqual(result["current_reverified_bytes"], sum(map(len, payloads.values())))
            extra = destination / "new-file"
            extra.write_bytes(b"must refuse")
            with self.assertRaisesRegex(V.VerificationError, "inventory differs"): V.verify(RUN)
            extra.unlink()
            path = destination / "raw/bag/data.mcap"
            before = path.stat()
            path.write_bytes(b"X" + payloads["raw/bag/data.mcap"][1:])
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            with self.assertRaisesRegex(V.VerificationError, "SHA256 differs"): V.verify(RUN)


if __name__ == "__main__":
    unittest.main()
