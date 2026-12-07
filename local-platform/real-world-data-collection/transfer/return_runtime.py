#!/usr/bin/env python3
"""Resilient runtime loop for the robot return worker.

This module intentionally has no ROS or cloud-SDK imports.  It is a small
supervisor which can be wrapped around the existing queue scanner and session
processor.  Storage errors (for example an unplugged USB disk returning EIO)
put the loop in a durable ``storage_error_wait`` state and are retried with
bounded exponential backoff.  Validation errors are deliberately *not*
handled here: callers must surface those as manual-review failures instead of
retrying or uploading a partial recording.

Runtime status and logs live below ``pipeline_root/logs`` on the system disk,
never below the recording/output disk.  Status writes are atomic and logging
uses a bounded rotating file.
"""
from __future__ import annotations

import errno
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable, Iterable, Optional

SCHEMA_VERSION = "vln-return-runtime-1"
DEFAULT_MIN_BACKOFF_S = 10.0
DEFAULT_MAX_BACKOFF_S = 300.0
DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_LOG_BACKUPS = 3

# Filesystem/mount failures which should wait and retry rather than terminate
# the process.  ENOENT is included because an unmounted path often presents as
# a missing directory; the caller still controls whether a path is created.
STORAGE_ERRNOS = frozenset({
    errno.EIO, errno.ENOSPC, errno.ESTALE, errno.EBUSY, errno.ENOTCONN,
    errno.EROFS, errno.ENOENT, errno.EACCES, errno.EPERM,
})
_STORAGE_TEXT = (
    "input/output error", "i/o error", "no space left", "stale file handle",
    "read-only file system", "transport endpoint", "device or resource busy",
    "not mounted", "permission denied",
)
_SECRET_RE = re.compile(
    r"(?i)(access[_-]?key|secret[_-]?key|password|passwd|token|credential)"
    r"(\s*[:=]\s*)[^\s,;]+"
)


class StorageTransientError(OSError):
    """Explicit transient storage failure for callbacks which wrap an error."""


def is_storage_error(exc: BaseException) -> bool:
    """Return whether *exc* is safe to retry as a storage/mount failure.

    ``ValueError`` and all non-OSError validation failures intentionally return
    false.  This prevents retrying an invalid manifest or silently accepting
    incomplete uploads.
    """
    if isinstance(exc, StorageTransientError):
        return True
    if not isinstance(exc, OSError):
        return False
    if getattr(exc, "errno", None) in STORAGE_ERRNOS:
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _STORAGE_TEXT)


def sanitized_error(exc: BaseException, *, limit: int = 500) -> str:
    """Produce a short error suitable for status/log files.

    Environment values are removed before writing; no credentials or complete
    SDK request strings are persisted by this module.
    """
    message = str(exc) or type(exc).__name__
    for name, value in os.environ.items():
        if any(part in name.upper() for part in ("SECRET", "PASSWORD", "TOKEN", "ACCESS_KEY")):
            if value:
                message = message.replace(value, "<redacted>")
    message = _SECRET_RE.sub(r"\1=<redacted>", message)
    return " ".join(message.split())[:limit]


def atomic_runtime_json(path: Path, payload: dict) -> None:
    """Atomically write a JSON status file and fsync its parent directory."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            # A failed cleanup must not mask the original write/rename error.
            pass


def make_runtime_logger(log_dir: Path, *, name: str = "vln.return_runtime",
                        max_bytes: int = DEFAULT_LOG_MAX_BYTES,
                        backups: int = DEFAULT_LOG_BACKUPS) -> logging.Logger:
    """Create a bounded logger rooted on the system/pipeline disk."""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    target = str((log_dir / "return_runtime.log").resolve())
    for existing in list(logger.handlers):
        if not getattr(existing, "_vln_runtime", False):
            continue
        if str(getattr(existing, "baseFilename", "")) == target:
            return logger
        # Tests and embedded callers may create one runtime per pipeline root;
        # do not retain a handler pointing into an already-removed temp root.
        logger.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass
    handler = RotatingFileHandler(target, maxBytes=max_bytes,
                                  backupCount=backups, encoding="utf-8")
    handler._vln_runtime = True
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    return logger


class ReturnRuntime:
    """Run a scanner/processor pair without allowing transient I/O to crash it.

    ``scan`` must return an iterable of session paths.  ``process`` receives a
    path and may return any value.  Both callbacks are supplied by the existing
    worker, so this class remains independent of ROS, MinIO and recorder code.
    """

    def __init__(self, *, pipeline_root: Path, scan: Callable[[], Iterable],
                 process: Callable[[object], object], poll_s: float = 5.0,
                 min_backoff_s: float = DEFAULT_MIN_BACKOFF_S,
                 max_backoff_s: float = DEFAULT_MAX_BACKOFF_S,
                 status_path: Optional[Path] = None,
                 logger: Optional[logging.Logger] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 stop_event: Optional[threading.Event] = None,
                 on_stopped: Optional[Callable[[dict], None]] = None):
        self.pipeline_root = Path(pipeline_root)
        self.log_dir = self.pipeline_root / "logs"
        self.status_path = Path(status_path) if status_path else self.log_dir / "return_runtime.json"
        self.scan = scan
        self.process = process
        self.poll_s = max(0.05, float(poll_s))
        self.min_backoff_s = max(0.0, float(min_backoff_s))
        self.max_backoff_s = max(self.min_backoff_s, float(max_backoff_s))
        self.logger = logger or make_runtime_logger(self.log_dir)
        self.sleep = sleep
        self.clock = clock
        self.stop_event = stop_event or threading.Event()
        self.on_stopped = on_stopped
        self._backoff = self.min_backoff_s
        self._status_write_failed = 0
        self._stopped_called = False
        self._status = {
            "schema_version": SCHEMA_VERSION,
            "pid": os.getpid(),
            "state": "starting",
            "updated_at_epoch": time.time(),
            "backoff_s": 0.0,
            "cycles": 0,
            "processed": 0,
            "storage_error_count": 0,
        }
        self._publish()

    @property
    def status(self) -> dict:
        return dict(self._status)

    def request_stop(self) -> None:
        self.stop_event.set()

    def _publish(self, **changes) -> None:
        self._status.update(changes)
        self._status["updated_at_epoch"] = time.time()
        try:
            atomic_runtime_json(self.status_path, self._status)
        except OSError as exc:
            self._status_write_failed += 1
            # Do not recurse through _publish.  The system-disk logger is the
            # fallback when status writes themselves are unavailable.
            try:
                self.logger.error("runtime status write failed: %s", sanitized_error(exc))
            except Exception:
                pass

    def _wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        # Event.wait makes SIGTERM/explicit stop responsive during long backoff.
        if hasattr(self.stop_event, "wait"):
            self.stop_event.wait(seconds)
        else:
            self.sleep(seconds)

    def run_once(self) -> int:
        """Run one scan/process cycle; transient I/O is raised to ``run_loop``.

        A callback ``ValueError`` is intentionally propagated unchanged.
        """
        sessions = list(self.scan())
        count = 0
        self._publish(state="processing", queue_count=len(sessions), backoff_s=0.0)
        for session in sessions:
            if self.stop_event.is_set():
                break
            self.process(session)
            count += 1
            self._status["processed"] = self._status.get("processed", 0) + 1
        self._backoff = self.min_backoff_s
        self._publish(state="idle", queue_count=max(0, len(sessions) - count), backoff_s=0.0)
        return count

    def run_loop(self, *, once: bool = False) -> dict:
        """Run until stopped.  ``once`` is useful for a deterministic smoke test."""
        try:
            while not self.stop_event.is_set():
                self._status["cycles"] = self._status.get("cycles", 0) + 1
                try:
                    self.run_once()
                except ValueError:
                    # Validation must remain visible to the worker/test caller.
                    self._publish(state="validation_error")
                    raise
                except OSError as exc:
                    if not is_storage_error(exc):
                        raise
                    delay = min(self.max_backoff_s, max(self.min_backoff_s, self._backoff or self.min_backoff_s))
                    self._status["storage_error_count"] = self._status.get("storage_error_count", 0) + 1
                    error = sanitized_error(exc)
                    self._publish(state="storage_error_wait", backoff_s=delay,
                                  last_error=error, last_error_type=type(exc).__name__)
                    try:
                        self.logger.warning("storage error; retrying in %.1fs: %s", delay, error)
                    except Exception:
                        pass
                    # ``--once`` is used by smoke/recovery probes and must not
                    # hang forever while a removable disk is absent.
                    if once:
                        break
                    self._wait(delay)
                    self._backoff = min(self.max_backoff_s, max(self.min_backoff_s, delay * 2))
                    continue
                if once:
                    break
                self._wait(self.poll_s)
        finally:
            self._publish(state="stopped", backoff_s=0.0)
            if not self._stopped_called:
                self._stopped_called = True
                if self.on_stopped:
                    self.on_stopped(self.status)
        return self.status


def run_runtime_loop(**kwargs) -> dict:
    """Convenience main-callable wrapper around :class:`ReturnRuntime`."""
    once = bool(kwargs.pop("once", False))
    runtime = ReturnRuntime(**kwargs)
    return runtime.run_loop(once=once)


def main(*, pipeline_root: Path, scan: Callable[[], Iterable],
         process: Callable[[object], object], **kwargs) -> dict:
    """Small embedding entry point for ``robot_return_worker.main``.

    The worker remains responsible for argument parsing, MinIO setup and
    signal wiring; this function only supplies the durable runtime loop.
    """
    return run_runtime_loop(pipeline_root=pipeline_root, scan=scan,
                            process=process, **kwargs)


__all__ = [
    "ReturnRuntime", "StorageTransientError", "atomic_runtime_json",
    "is_storage_error", "main", "make_runtime_logger", "run_runtime_loop", "sanitized_error",
]
