"""Durable session writes, closed-bag checks, and supervised return worker."""
from __future__ import annotations

import json
import os
import signal
import shutil
import sqlite3
import subprocess
import sys
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class SessionLease:
    """Recorder and uploader share an advisory lock; never unlink the lock file."""
    def __init__(self, session: Path):
        self.path = session / ".session.lock"
        self.stream: Any = None

    def acquire(self) -> None:
        if self.stream is not None:
            return
        if self.path.is_symlink():
            raise RuntimeError("session lock may not be a symlink")
        stream = self.path.open("a+b")
        try:
            if os.name == "posix":
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                import msvcrt
                if stream.tell() == 0:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except BaseException:
            stream.close()
            raise
        self.stream = stream

    def release(self) -> None:
        if self.stream is None:
            return
        stream, self.stream = self.stream, None
        try:
            if os.name == "posix":
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            else:
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            stream.close()


def sync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        if temporary.exists():
            temporary.unlink()


def atomic_json(path: Path, value: Any) -> None:
    atomic_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def inspect_bag(bag: Path) -> dict[str, Any]:
    """Trust metadata only after confirming the declared storage and files agree.

    PyYAML is installed with ROS2; no ROS runtime is imported here. Opening the
    bag for derivation provides the subsequent full record/decode verification.
    """
    import yaml

    metadata_path = bag / "metadata.yaml"
    if not metadata_path.is_file():
        raise RuntimeError("metadata.yaml missing: ros2 bag did not close successfully")
    info = (yaml.safe_load(metadata_path.read_text(encoding="utf-8")) or {}).get("rosbag2_bagfile_information")
    if not isinstance(info, dict):
        raise RuntimeError("invalid rosbag2 metadata")
    storage = info.get("storage_identifier")
    if storage not in {"mcap", "sqlite3"}:
        raise RuntimeError(f"unsupported actual storage: {storage!r}")
    relative_paths = info.get("relative_file_paths")
    if not isinstance(relative_paths, list) or not relative_paths:
        raise RuntimeError("metadata contains no bag files")
    if int(info.get("message_count", 0)) <= 0:
        raise RuntimeError("bag is empty; it cannot be returned as a successful recording")
    root = bag.resolve()
    for relative in relative_paths:
        file = (bag / str(relative)).resolve()
        if not file.is_relative_to(root) or file == root or not file.is_file():
            raise RuntimeError(f"invalid or missing bag data file: {relative}")
        with file.open("rb") as stream:
            prefix = stream.read(16)
            if storage == "mcap":
                if file.suffix != ".mcap" or file.stat().st_size < 16 or prefix[:8] != b"\x89MCAP0\r\n":
                    raise RuntimeError(f"metadata says MCAP but file does not: {relative}")
                stream.seek(-8, os.SEEK_END)
                if stream.read(8) != b"\x89MCAP0\r\n":
                    raise RuntimeError(f"MCAP closing magic missing: {relative}")
            elif file.suffix != ".db3" or prefix != b"SQLite format 3\x00":
                raise RuntimeError(f"metadata says sqlite3 but file does not: {relative}")
        if storage == "sqlite3":
            with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as database:
                if database.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise RuntimeError(f"sqlite integrity check failed: {relative}")
                tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"messages", "topics"}.issubset(tables):
                    raise RuntimeError(f"sqlite file is not a ROS bag: {relative}")
    return {"storage_id": storage, "storage_identifier": storage,
            "message_count": int(info["message_count"]), "relative_file_paths": relative_paths,
            "starting_time": info.get("starting_time"), "duration": info.get("duration"),
            "topics_with_message_count": info.get("topics_with_message_count", [])}


def signal_process(proc: subprocess.Popen, sig: int) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            if os.getpgid(proc.pid) != proc.pid:
                raise RuntimeError("refusing to signal a process outside its owned process group")
            os.killpg(proc.pid, sig)
        else:
            proc.send_signal(sig)
    except ProcessLookupError:
        pass


def build_downsample_commands(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand a camera-downsample config into supervised ROS node commands.

    ``ros2 bag record`` cannot drop frames, so the recorder republishes each
    camera onto a derived topic at a fixed rate and records that instead.  RGB
    needs one ``camera_decimator`` node; depth needs a decimator (onto an
    internal ``<in>_10hz`` topic) plus an ``image_transport republish`` node
    that compresses it to compressedDepth published on the recorded ``out``.

    The decimator (``camera_decimator.py``, a sibling of this module) publishes
    the freshest frame of each ``1/rate`` window.  It replaces
    ``topic_tools throttle messages``, which only interval-gates and so
    undershoots the target -- badly so when the source rate is near the target.

    Returns one entry per OS process: ``{"name", "topic", "argv"}``.  Kept as a
    pure function so command construction is unit-testable without a ROS runtime.
    The republish CLI differs slightly between ROS distros; verify the argument
    form against the distro ``run_web.sh`` actually sources before deployment.
    """
    default_hz = float(config.get("rate_hz", 10.0))
    decimator = str(Path(__file__).resolve().parent / "camera_decimator.py")
    commands: list[dict[str, Any]] = []
    for camera in config.get("cameras", []):
        source = str(camera["in"])
        out = str(camera["out"])
        hz = float(camera.get("hz", default_hz))
        kind = str(camera.get("kind", "rgb"))
        if kind == "depth" and camera.get("compress_depth", True):
            # Raw 16UC1 depth: decimate the full-rate source onto an internal
            # ``<in>_10hz`` topic (not recorded), then compress that to
            # compressedDepth (PNG) published directly on the recorded name.
            # Jazzy's republish ignores a positional out transport and does not
            # cascade a base ``out`` remap onto the transport subtopic, so set
            # out_transport as a parameter and remap the exact published name.
            decimated = f"{source}_10hz"
            commands.append({
                "name": f"decimate:{decimated}",
                "topic": decimated,
                "argv": [sys.executable, decimator, "--in", source, "--out", decimated, "--rate", repr(hz)],
            })
            commands.append({
                "name": f"compress:{out}",
                "topic": out,
                "argv": ["ros2", "run", "image_transport", "republish", "raw",
                         "--ros-args", "-p", "out_transport:=compressedDepth",
                         "-r", f"in:={decimated}", "-r", f"out/compressedDepth:={out}"],
            })
        else:
            # RGB source is already compressed; resample straight onto the
            # recorded topic.
            commands.append({
                "name": f"decimate:{out}",
                "topic": out,
                "argv": [sys.executable, decimator, "--in", source, "--out", out, "--rate", repr(hz)],
            })
    return commands


class CameraDownsampler:
    """Supervise topic throttle/compress nodes that feed the recorder.

    Mirrors :class:`ReturnWorker`: each node is its own process group
    (``start_new_session=True``), restarted on crash by a monitor thread, and
    reaped with :func:`signal_process` on shutdown.  Runs for the whole service
    lifetime (not per recording) so the derived topics exist in the ROS graph
    before pre-record verification subscribes to them.
    """
    def __init__(self, pipeline_root: Path, commands: list[dict[str, Any]],
                 env: dict[str, str], poll: float = 2):
        self.pipeline_root = pipeline_root.resolve()
        self.commands = [dict(command) for command in commands]
        self.env = dict(env)
        self.poll = poll
        self.processes: dict[str, subprocess.Popen] = {}
        self.thread: threading.Thread | None = None
        self.stopping = threading.Event()
        self.lock = threading.RLock()
        self.error = ""
        self.restarts = 0

    def _spawn(self, command: dict[str, Any]) -> None:
        logs = self.pipeline_root / "logs" / "camera_downsample"
        logs.mkdir(parents=True, exist_ok=True)
        safe = command["name"].replace("/", "_").replace(":", "_")
        with (logs / f"{safe}.log").open("ab", buffering=0) as log:
            self.processes[command["name"]] = subprocess.Popen(
                command["argv"], env=self.env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )

    def start(self) -> None:
        with self.lock:
            if self.thread is not None:
                return
            for command in self.commands:
                try:
                    self._spawn(command)
                except Exception as exc:
                    self.error = f"{command['name']}: {exc}"
            self.thread = threading.Thread(target=self._monitor, name="camera-downsample-supervisor", daemon=True)
            self.thread.start()

    def _monitor(self) -> None:
        while not self.stopping.wait(self.poll):
            with self.lock:
                if self.stopping.is_set():
                    return
                for command in self.commands:
                    proc = self.processes.get(command["name"])
                    if proc is not None and proc.poll() is None:
                        continue
                    if proc is not None:
                        self.error = f"{command['name']} exited rc={proc.returncode}"
                        self.processes.pop(command["name"], None)
                    try:
                        self._spawn(command)
                        self.restarts += 1
                    except Exception as exc:
                        self.error = f"{command['name']}: {exc}"

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            running = sum(1 for proc in self.processes.values() if proc.poll() is None)
            return {"enabled": bool(self.commands), "running": running, "expected": len(self.commands),
                    "topics": [command["topic"] for command in self.commands],
                    "restarts": self.restarts, "error": self.error}

    def stop(self) -> None:
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=self.poll + 1)
        with self.lock:
            procs = list(self.processes.values())
            self.processes.clear()
        for proc in procs:
            signal_process(proc, signal.SIGTERM)
        for proc in procs:
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                signal_process(proc, signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)
                proc.wait(timeout=5)


class ReturnWorker:
    """Child belongs to the web service; restart on crash, reap on shutdown.

    For an independently managed systemd worker use --no-return-worker. Both
    modes use the same durable LOCAL_READY queue and environment credentials.
    """
    def __init__(self, pipeline_root: Path, output: Path, env: dict[str, str], poll: float = 5):
        self.pipeline_root = pipeline_root.resolve()
        self.output = output.resolve()
        self.env = dict(env)
        self.poll = poll
        self.process: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.stopping = threading.Event()
        self.lock = threading.RLock()
        self.error = ""
        self.restarts = 0
        self.last_exit_at = ""
        self.last_exit_code: int | None = None

    @staticmethod
    def _timestamp() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _spawn(self) -> None:
        # Local import avoids the recorder_storage -> atomic_json import cycle.
        from recorder_storage import require_storage_mount
        require_storage_mount(self.output)
        script = self.pipeline_root / "robot_return_worker.py"
        if not script.is_file():
            raise RuntimeError(f"return worker missing: {script}; set VLN_PIPELINE_ROOT")
        # Keep supervisor diagnostics on the pipeline/root filesystem.  The
        # recording disk may be full, disconnected, or returning EIO; placing
        # the only worker log there can make the worker fail before it can
        # report or back off.
        logs = self.pipeline_root / "logs" / "return_worker"
        logs.mkdir(parents=True, exist_ok=True)
        command = [self.env.get("VLN_PIPELINE_PYTHON", sys.executable), str(script),
                   "--output", str(self.output), "--poll", str(self.poll)]
        # Background hashing/upload must yield CPU and disk priority to recording.
        if os.name == "posix":
            if shutil.which("nice"):
                command = ["nice", "-n", "10", *command]
            if shutil.which("ionice"):
                command = ["ionice", "-c", "2", "-n", "7", *command]
        with (logs / "return_worker.log").open("ab", buffering=0) as log:
            self.process = subprocess.Popen(
                command,
                env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self.error = ""

    def start(self) -> None:
        with self.lock:
            if self.thread is not None:
                return
            from recorder_storage import storage_mount_status
            mount_status = storage_mount_status(self.output)
            if mount_status["ok"]:
                self._spawn()
            else:
                self.error = mount_status["reason"]
            self.thread = threading.Thread(target=self._monitor, name="return-worker-supervisor", daemon=True)
            self.thread.start()

    def _monitor(self) -> None:
        while not self.stopping.wait(self.poll):
            with self.lock:
                if self.stopping.is_set():
                    return
                if self.process is None or self.process.poll() is not None:
                    if self.process is not None:
                        self.last_exit_code = self.process.returncode
                        self.last_exit_at = self._timestamp()
                        self.error = f"return worker exited rc={self.last_exit_code}"
                        self.process = None
                    try:
                        self._spawn()
                        self.restarts += 1
                    except Exception as exc:
                        self.error = str(exc)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {"enabled": True, "running": self.process is not None and self.process.poll() is None,
                    "restarts": self.restarts, "error": self.error,
                    "last_exit_at": self.last_exit_at, "last_exit_code": self.last_exit_code}

    def stop(self) -> None:
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=self.poll + 1)
        with self.lock:
            proc = self.process
            if proc is None:
                return
            signal_process(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                signal_process(proc, signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)
                proc.wait(timeout=5)
            self.process = None
