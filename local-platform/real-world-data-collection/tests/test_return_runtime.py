import errno
import json
import logging
from pathlib import Path
import tempfile
import unittest

from return_runtime import (
    ReturnRuntime,
    atomic_runtime_json,
    is_storage_error,
    make_runtime_logger,
    sanitized_error,
)


class StopAfterWaits:
    def __init__(self, limit):
        self.limit = limit
        self.waits = []
        self.stopped = False

    def is_set(self):
        return self.stopped

    def set(self):
        self.stopped = True

    def wait(self, seconds):
        self.waits.append(seconds)
        if len(self.waits) >= self.limit:
            self.stopped = True


class ReturnRuntimeTests(unittest.TestCase):
    def tearDown(self):
        # The production service keeps its handler for its lifetime; tests
        # explicitly close it so TemporaryDirectory can be removed on Windows.
        logger = logging.getLogger("vln.return_runtime")
        for handler in list(logger.handlers):
            if getattr(handler, "_vln_runtime", False):
                logger.removeHandler(handler)
                handler.close()

    def test_atomic_status_and_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "logs" / "runtime.json"
            atomic_runtime_json(target, {"state": "idle", "n": 1})
            self.assertEqual(json.loads(target.read_text()), {"state": "idle", "n": 1})
            logger = make_runtime_logger(root / "logs", max_bytes=64, backups=2)
            for _ in range(20):
                logger.info("a bounded log line that forces rotation")
            for handler in logger.handlers:
                handler.flush()
            self.assertTrue((root / "logs" / "return_runtime.log").is_file())
            self.assertLessEqual(len(list((root / "logs").glob("return_runtime.log*"))), 3)
            logger.handlers[0].close()

    def test_transient_eio_retries_with_bounded_exponential_backoff(self):
        calls = []
        failures = [OSError(errno.EIO, "Input/output error"),
                    OSError(errno.EIO, "Input/output error")]

        def scan():
            calls.append("scan")
            if failures:
                raise failures.pop(0)
            return []

        event = StopAfterWaits(3)
        stopped = []
        with tempfile.TemporaryDirectory() as directory:
            runtime = ReturnRuntime(
                pipeline_root=Path(directory), scan=scan, process=lambda _: None,
                poll_s=0.1, min_backoff_s=10, max_backoff_s=300,
                logger=logging.getLogger("return-runtime-test-eio"),
                stop_event=event, on_stopped=lambda status: stopped.append(status),
            )
            result = runtime.run_loop()
            self.assertEqual(len(calls), 3)
            self.assertEqual(event.waits[:2], [10.0, 20.0])
            self.assertEqual(result["state"], "stopped")
            self.assertEqual(result["storage_error_count"], 2)
            self.assertEqual(len(stopped), 1)

    def test_value_error_is_not_retried_or_swallowed(self):
        scans = []

        def scan():
            scans.append(1)
            return ["session"]

        with tempfile.TemporaryDirectory() as directory:
            event = StopAfterWaits(5)
            runtime = ReturnRuntime(
                pipeline_root=Path(directory), scan=scan,
                process=lambda _: (_ for _ in ()).throw(ValueError("manifest checksum mismatch")),
                logger=logging.getLogger("return-runtime-test-value"),
                stop_event=event,
            )
            with self.assertRaises(ValueError):
                runtime.run_loop()
            self.assertEqual(len(scans), 1)
            self.assertEqual(runtime.status["state"], "stopped")

    def test_sanitizes_credentials_and_classifies_only_storage_failures(self):
        error = RuntimeError("secret_key=do-not-write token=abc123")
        sanitized = sanitized_error(error)
        self.assertNotIn("do-not-write", sanitized)
        self.assertNotIn("abc123", sanitized)
        self.assertTrue(is_storage_error(OSError(errno.EIO, "bad disk")))
        self.assertFalse(is_storage_error(ValueError("bad manifest")))


if __name__ == "__main__":
    unittest.main()
