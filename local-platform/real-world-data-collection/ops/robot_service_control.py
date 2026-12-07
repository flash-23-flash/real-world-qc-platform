#!/usr/bin/env python3
"""Supervise one recorder process and expose guarded systemd controls.

This module never starts a recording, controls motion, or signals a process group.
It is also usable inside an existing ROS container, in that container's PID
namespace, provided the deployment directory is bind-mounted at the same path.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

BUSY_PHASES = frozenset({"recording", "starting", "stopping", "verifying", "packing", "awaiting_result"})
IDLE_PHASES = frozenset({"idle", "verified", "verify_failed", "done", "completed", "aborted", "interrupted", "error", "failed"})


class ControlError(RuntimeError):
    """A service action was refused or could not be verified."""


def read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 128 * 1024:
        raise ControlError("Expected a regular, bounded JSON state file")
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        raise ControlError("Cannot read the service state file") from None
    if not isinstance(result, dict):
        raise ControlError("Service state must be a JSON object")
    return result


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    if path.is_symlink():
        raise ControlError("Refusing a symlinked runtime PID file")
    handle, temporary = tempfile.mkstemp(prefix=".runtime-pid-", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def process_info(pid: int, proc_root: Path = Path("/proc")) -> dict[str, Any] | None:
    """Read Linux start time safely even when the process name contains spaces."""
    try:
        raw = (proc_root / str(pid) / "stat").read_text(encoding="utf-8")
        fields = raw[raw.rindex(")") + 2:].split()
        if fields[0] == "Z":
            return None
        # fields[0] is field 3 (state); field 22 is starttime.
        start_time = fields[19]
        if not start_time.isdigit():
            raise ValueError("bad starttime")
        command = (proc_root / str(pid) / "cmdline").read_bytes()
        return {"start_time": start_time,
                "cmdline": [part.decode("utf-8", errors="replace") for part in command.split(b"\0") if part]}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, IndexError):
        raise ControlError("Cannot verify the recorder process identity") from None


def release_directory(value: Path) -> Path:
    if not value.is_absolute() or any(p.is_symlink() for p in (value, *value.parents)):
        raise ControlError("Release must be an absolute path without symlinks")
    if not value.is_dir():
        raise ControlError("Release directory does not exist")
    return value.resolve()


def command_matches(command: list[str], release: Path) -> bool:
    root = str(release)
    for argument in command:
        candidate = argument.split("=", 1)[1] if argument.startswith("--") and "=" in argument else argument
        if candidate == root or candidate.startswith(root + "/"):
            return True
    return False


def read_runtime(release: Path) -> dict[str, Any] | None:
    path = release / "runtime_pid.json"
    if not path.exists() and not path.is_symlink():
        return None
    state = read_json(path)
    pid = state.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
        raise ControlError("Invalid recorder PID; refusing to signal it")
    if not isinstance(state.get("start_time"), str) or not state["start_time"].isdigit():
        raise ControlError("Invalid recorder process start time")
    if state.get("release") != str(release):
        raise ControlError("Runtime PID state belongs to a different release")
    return state


def runtime_run(release: Path) -> int:
    release = release_directory(release)
    launcher = release / "launch.sh"
    if launcher.is_symlink() or not launcher.is_file():
        raise ControlError("Release launch.sh is missing or symlinked")
    previous = read_runtime(release)
    if previous is not None:
        current = process_info(previous["pid"])
        if current and current["start_time"] == previous["start_time"]:
            if not command_matches(current["cmdline"], release):
                raise ControlError("Live PID state has an unexpected command; refusing to replace it")
            raise ControlError("This recorder release already has a running process")
    current = process_info(os.getpid())
    if current is None:
        raise ControlError("Cannot determine this process's start time")
    atomic_json(release / "runtime_pid.json", {"pid": os.getpid(), "start_time": current["start_time"],
                                               "release": str(release)})
    os.execv("/bin/bash", ["bash", str(launcher)])
    return 0


def runtime_stop(release: Path, timeout: float = 140.0) -> int:
    release = release_directory(release)
    state = read_runtime(release)
    if state is None:
        return 0
    pid = state["pid"]
    info = process_info(pid)
    if info is None:
        return 0
    if info["start_time"] != state["start_time"] or not command_matches(info["cmdline"], release):
        raise ControlError("Recorder PID identity changed; no signal was sent")
    descriptor: int | None = None
    try:
        # pidfd anchors the signal to this process even if Linux recycles its PID.
        if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            try:
                descriptor = os.pidfd_open(pid)
            except ProcessLookupError:
                return 0
            except OSError as exc:
                raise ControlError("Cannot acquire a safe process handle; no signal was sent") from exc
        else:
            raise ControlError("Safe stop requires Linux pidfd support and Python 3.9+; no signal was sent")
        latest = process_info(pid)
        if latest is None:
            return 0
        if latest["start_time"] != state["start_time"] or not command_matches(latest["cmdline"], release):
            raise ControlError("Recorder PID changed before stop; no signal was sent")
        try:
            signal.pidfd_send_signal(descriptor, signal.SIGTERM)
        except ProcessLookupError:
            return 0
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            current = process_info(pid)
            if current is None or current["start_time"] != state["start_time"]:
                return 0
            time.sleep(.25)
        raise ControlError("Recorder did not exit within the stop timeout; no SIGKILL was sent")
    finally:
        if descriptor is not None:
            os.close(descriptor)


def load_service_state(path: Path) -> dict[str, Any]:
    state = read_json(path)
    if state.get("unit") != "vln-recorder.service":
        raise ControlError("Unexpected systemd unit in deployment state")
    try:
        address = ipaddress.ip_address(state["host"])
        if address.is_multicast:
            raise ValueError("multicast")
        port = state["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("port")
        if not isinstance(state["robot_id"], str) or not state["robot_id"]:
            raise ValueError("robot ID")
        output = PurePosixPath(state["output_root"])
        if not output.is_absolute() or ".." in output.parts:
            raise ValueError("output")
    except (ValueError, KeyError, TypeError):
        raise ControlError("Invalid recorder endpoint or identity in deployment state") from None
    return state


def endpoint(state: dict[str, Any]) -> str:
    address = ipaddress.ip_address(state["host"])
    if address.is_unspecified:
        host = "127.0.0.1" if address.version == 4 else "::1"
    else:
        host = str(address)
    if ":" in host:
        host = "[" + host + "]"
    return f"http://{host}:{state['port']}"


def request_json(state: dict[str, Any], route: str = "/api/status", *, method: str = "GET") -> dict[str, Any]:
    request = Request(endpoint(state) + route, data=b"{}" if method == "POST" else None,
                      headers={"Content-Type": "application/json"}, method=method)
    try:
        with urlopen(request, timeout=3) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("response too large")
        result = json.loads(raw)
    except (OSError, URLError, ValueError):
        raise ConnectionError("Recorder HTTP endpoint is unavailable or returned invalid JSON") from None
    if not isinstance(result, dict):
        raise ConnectionError("Recorder HTTP endpoint returned an invalid response")
    if (result.get("robot_id") != state["robot_id"] or
            result.get("output_root") != state["output_root"] or "return_worker" not in result):
        raise ControlError("HTTP endpoint belongs to another service or recording configuration")
    return result


def systemctl(*arguments: str, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", *arguments], check=False, text=True, capture_output=capture)


def require_idle(state: dict[str, Any]) -> None:
    try:
        status = request_json(state)
    except ConnectionError:
        active = systemctl("is-active", state["unit"], capture=True)
        # Also refuse activating/deactivating/unknown states, not only active.
        if active.returncode != 0 and active.stdout.strip() in {"inactive", "failed", "unknown"}:
            return
        raise ControlError("Cannot confirm the running recorder is idle; stop/restart was refused") from None
    phase = status.get("phase")
    if (phase in BUSY_PHASES or phase not in IDLE_PHASES or status.get("pending_result") or
            status.get("recording", {}).get("active")):
        raise ControlError(f"Recorder is not idle (phase={phase}); finish the recording/result in the web page first")


def verify(state: dict[str, Any], timeout: float = 45.0) -> int:
    status = request_json(state)
    if status.get("phase") in BUSY_PHASES or status.get("pending_result"):
        raise ControlError("Recorder is busy; topic verification was not started")
    status = request_json(state, "/api/verify", method="POST")
    deadline = time.monotonic() + timeout
    while status.get("phase") == "verifying" and time.monotonic() < deadline:
        time.sleep(.5)
        status = request_json(state)
    print(json.dumps(status, ensure_ascii=False, indent=2))
    if status.get("phase") == "verifying":
        raise ControlError("Topic verification has not completed within 45 seconds; inspect the web page")
    return 0 if status.get("phase") == "verified" else 1


def ctl(state_file: Path, action: str) -> int:
    state = load_service_state(state_file)
    if action in {"start", "stop", "restart", "verify"} and os.geteuid() != 0:
        raise ControlError("Run this command with sudo")
    if action in {"stop", "restart"}:
        require_idle(state)
    if action in {"start", "stop", "restart"}:
        return systemctl(action, state["unit"]).returncode
    if action == "logs":
        return subprocess.run(["journalctl", "-u", state["unit"], "-n", "100", "--no-pager"], check=False).returncode
    if action == "status":
        result = systemctl("status", state["unit"], "--no-pager")
        try:
            print(json.dumps(request_json(state), ensure_ascii=False, indent=2))
        except ConnectionError as exc:
            print(str(exc), file=sys.stderr)
            return result.returncode or 1
        return result.returncode
    if action == "verify":
        return verify(state)
    raise ControlError("Unknown service action")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "stop"):
        commands.add_parser(name).add_argument("--release", required=True, type=Path)
    control = commands.add_parser("ctl")
    control.add_argument("--state", required=True, type=Path)
    control.add_argument("action", choices=("start", "stop", "restart", "status", "logs", "verify"))
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return runtime_run(args.release)
        if args.command == "stop":
            return runtime_stop(args.release)
        return ctl(args.state, args.action)
    except (ControlError, OSError) as exc:
        print(f"Recorder control: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
