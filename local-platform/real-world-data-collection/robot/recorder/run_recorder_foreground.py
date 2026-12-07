#!/usr/bin/env python3
"""Exec the recorder web service in the foreground; never start a recording.

Suitable for PID 1 in a dedicated recorder container. Unlike start_record_auto,
this entrypoint does not fork, probe/reuse another server, or write a PID file.
The shell launcher execs Python, so container signals reach the recorder itself.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any

from robot_profile import apply_environment, load_profile

HERE = Path(__file__).resolve().parent
MINIO_KEYS = frozenset({"MINIO_ENDPOINT", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY",
                        "MINIO_BUCKET", "MINIO_PREFIX", "MINIO_REGION", "MINIO_SECURE"})


def checked_path(value: str | Path, label: str, *, directory: bool = False) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(f"{label} must be an absolute path without parent traversal")
    # Reject symlinked parents as well as a symlink at the final component.
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError(f"{label} may not contain symlinks")
    if not (path.is_dir() if directory else path.is_file()):
        raise ValueError(f"{label} does not exist or has the wrong type")
    return path.resolve()


def read_object(path: Path, label: str) -> dict[str, Any]:
    if path.stat().st_size > 128 * 1024:
        raise ValueError(f"{label} is too large")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise ValueError(f"{label} cannot be read as JSON") from None
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def prepare_launch(profile_file: str | Path | None = None, *,
                   installation_root: Path = HERE) -> tuple[list[str], dict[str, str]]:
    """Validate a provisioned installation and return argv/env, without spawning.

    robot_profile.apply_environment adds defaults to this process, just as the
    existing background entrypoint does. This function neither writes files nor
    sends requests to ROS/the recorder. Call it once in the launching process.
    """
    installed = checked_path(installation_root, "installation root", directory=True)
    profile_path = checked_path(profile_file or os.environ.get("VLN_PROFILE") or
                                installed / "robot_profile.json", "profile")
    if profile_path.parent != installed:
        raise ValueError("profile must be directly inside the installation root")
    raw = read_object(profile_path, "profile")
    profile = load_profile(profile_path, require_file=True)
    root = checked_path(profile["pipeline_root"], "pipeline root", directory=True)
    if root != installed:
        raise ValueError("profile pipeline root differs from this installation")
    robot_id = profile["robot_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", robot_id):
        raise ValueError("robot ID must contain only letters, digits, underscores or hyphens")
    output = checked_path(profile["output_root"], "output root", directory=True)
    if output == root or output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError("recording output and code directories must not overlap")
    if not os.access(output, os.W_OK | os.X_OK):
        raise ValueError("recording output is not writable by the recorder user")

    def code_file(value: str, fallback: str, label: str) -> Path:
        candidate = Path(value or fallback)
        result = checked_path(candidate if candidate.is_absolute() else root / candidate, label)
        if not result.is_relative_to(root):
            raise ValueError(f"{label} must stay inside the installation root")
        return result

    recorder = profile["recorder"]
    launcher = code_file("", "recorder_integrated/scripts/run_web.sh", "shell launcher")
    code_file("", "recorder_integrated/scripts/web_recorder.py", "recorder script")
    config = code_file(recorder.get("config", ""), "recorder_integrated/config/rec.conf", "topic config")
    task = code_file(recorder.get("task", ""), "recorder_integrated/config/navigation_task.json", "task config")
    read_object(task, "task config")
    if recorder["storage"] not in {"mcap", "sqlite3"}:
        raise ValueError("unsupported recording storage")
    if not 1 <= recorder["port"] <= 65535:
        raise ValueError("recorder port is out of range")
    try:
        bind_address = ipaddress.ip_address(recorder["host"])
    except ValueError:
        raise ValueError("recorder host must be a literal IP address") from None
    if bind_address.is_multicast:
        raise ValueError("recorder host may not be a multicast address")
    raw_recorder = raw.get("recorder", {})
    enabled = raw_recorder.get("return_worker", True)
    if not isinstance(enabled, bool):
        raise ValueError("recorder.return_worker must be a boolean")
    policy = profile["storage_policy"]
    fields = ("reserve_gb", "stop_free_gb", "resume_free_gb", "max_backlog_gb", "max_session_gb")
    if not all(math.isfinite(policy[name]) for name in fields):
        raise ValueError("storage limits must be finite")
    if not (0 < policy["reserve_gb"] < policy["stop_free_gb"] < policy["resume_free_gb"]):
        raise ValueError("storage limits require 0 < reserve < stop < resume")
    if policy["max_backlog_gb"] <= 0 or policy["max_session_gb"] < 0:
        raise ValueError("invalid backlog or per-session storage limit")

    apply_environment(profile)
    env = os.environ.copy()
    env.update(VLN_PROFILE=str(profile_path), VLN_PIPELINE_ROOT=str(root),
               VLN_RECORD_OUTPUT=str(output), VLN_ROBOT_ID=robot_id,
               PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    overlay = recorder.get("pythonpath", "")
    if overlay:
        for component in overlay.split(os.pathsep):
            checked_path(component, "recorder dependency overlay", directory=True)
        env["PYTHONPATH"] = overlay + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if enabled:
        code_file("", "robot_return_worker.py", "return worker script")
        public_key = code_file(profile["receipt_public_key"], "", "CPFS receipt public key")
        env["VLN_CPFS_RECEIPT_PUBLIC_KEY"] = str(public_key)
        interpreter = Path(profile.get("pipeline_python") or "/usr/bin/python3")
        # Python executables are commonly symlinks; unlike data/config paths,
        # resolving an explicit provisioned interpreter is legitimate.
        if not interpreter.is_absolute() or not interpreter.is_file() or not os.access(interpreter, os.X_OK):
            raise ValueError("worker interpreter must be an existing executable absolute path")
        env["VLN_PIPELINE_PYTHON"] = str(interpreter)
        credentials = Path(env.get("VLN_CREDENTIALS_FILE") or root / "credentials.json")
        if credentials.exists() or credentials.is_symlink():
            credentials = checked_path(credentials, "credentials file")
            if os.name == "posix" and stat.S_IMODE(credentials.stat().st_mode) & 0o077:
                raise ValueError("credentials file must not be accessible to group or other users")
            for key, value in read_object(credentials, "credentials file").items():
                if key not in MINIO_KEYS or not isinstance(value, (str, bool)):
                    raise ValueError("credentials file contains an unsupported field or value type")
                env[key] = ("1" if value else "0") if isinstance(value, bool) else value
        if not all(env.get(key, "").strip() for key in ("MINIO_ENDPOINT", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY")):
            raise ValueError("automatic return requires a MinIO endpoint and private access credentials")

    command = ["bash", str(launcher), "--host", recorder["host"], "--port", str(recorder["port"]),
               "--output", str(output), "--robot-id", robot_id, "--config", str(config),
               "--task", str(task), "--storage", recorder["storage"], "--pipeline-root", str(root)]
    for name in fields:
        command += ["--" + name.replace("_", "-"), str(policy[name])]
    if recorder["all_topics"]:
        command.append("--all-topics")
    if policy["disk_only"]:
        command.append("--disk-only")
    if not enabled:
        command.append("--no-return-worker")
    return command, env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path)
    args = parser.parse_args(argv)
    try:
        command, env = prepare_launch(args.profile)
    except Exception:
        # Neither malformed credential contents nor inherited secret environment
        # values may be exposed through a traceback in container/service logs.
        print("Recorder startup validation failed; inspect the provisioned profile, paths and credentials.", file=sys.stderr)
        return 1
    os.execvpe(command[0], command, env)
    return 0  # reachable only with a mocked exec in isolated tests


if __name__ == "__main__":
    raise SystemExit(main())
