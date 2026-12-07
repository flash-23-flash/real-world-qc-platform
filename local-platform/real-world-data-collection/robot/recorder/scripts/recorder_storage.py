"""Bounded, read-only telemetry and durable disk admission (decimal GB)."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from recorder_runtime import atomic_json

GB = 1_000_000_000


def _mount_unescape(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _device_number(value: int) -> str:
    return f"{os.major(value)}:{os.minor(value)}"


def _check_filesystem_uuid(source: str, expected_uuid: str, device: str) -> None:
    """Validate the mounted block device without trusting a directory marker."""
    if not re.fullmatch(r"[A-Za-z0-9-]+", expected_uuid):
        raise RuntimeError("invalid configured filesystem UUID")
    by_uuid = Path("/dev/disk/by-uuid") / expected_uuid
    if by_uuid.exists():
        identity = by_uuid.stat()
        if not stat.S_ISBLK(identity.st_mode) or _device_number(identity.st_rdev) != device:
            raise RuntimeError("mounted device does not match configured filesystem UUID")
        return
    # Docker frequently exposes /dev/sda1 without udev's by-uuid links.
    if not source.startswith("/dev/") or not stat.S_ISBLK(Path(source).stat().st_mode):
        raise RuntimeError("cannot resolve external storage block device")
    if _device_number(Path(source).stat().st_rdev) != device:
        raise RuntimeError("mount source device identity differs from mounted filesystem")
    result = subprocess.run(["blkid", "-s", "UUID", "-o", "value", source],
                            capture_output=True, text=True, timeout=2, check=False)
    if result.returncode != 0 or result.stdout.strip().casefold() != expected_uuid.casefold():
        raise RuntimeError("mounted filesystem UUID does not match configured UUID")


def storage_mount_status(output: Path) -> dict[str, Any]:
    """Optional external-disk guard. Failure never creates anything on rootfs.

    A mount path alone is insufficient: the mount must be present in this
    process's namespace, writable, and backed by the explicitly pinned UUID.
    """
    configured = os.environ.get("VLN_RECORDING_MOUNT", "").strip()
    expected_uuid = os.environ.get("VLN_RECORDING_FS_UUID", "").strip()
    status: dict[str, Any] = {"configured": bool(configured or expected_uuid), "ok": True,
                             "mount": configured, "uuid": expected_uuid, "reason": ""}
    if not status["configured"]:
        return status
    try:
        if not configured or not expected_uuid or not Path(configured).is_absolute():
            raise RuntimeError("both absolute VLN_RECORDING_MOUNT and VLN_RECORDING_FS_UUID are required")
        mount = Path(configured).resolve()
        target = output.resolve()
        if target != mount and not target.is_relative_to(mount):
            raise RuntimeError("recording output is outside the required external mount")
        matches = []
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            left, separator, right = line.partition(" - ")
            fields, filesystem = left.split(), right.split()
            if not separator or len(fields) < 6 or len(filesystem) < 3:
                continue
            if Path(_mount_unescape(fields[4])) == mount:
                matches.append((fields, filesystem))
        if not matches:
            raise RuntimeError("required external filesystem is not mounted")
        if len(matches) != 1:
            raise RuntimeError("multiple mounts overlap the required external mount")
        fields, filesystem = matches[0]
        options = set(fields[5].split(",")) | set(filesystem[2].split(","))
        if "ro" in options or "rw" not in options:
            raise RuntimeError("external filesystem is read-only")
        device = fields[2]
        if _device_number(mount.stat().st_dev) != device:
            raise RuntimeError("external mount device changed during inspection")
        existing = target
        while not existing.exists() and existing != mount:
            existing = existing.parent
        if _device_number(existing.stat().st_dev) != device:
            raise RuntimeError("recording output is backed by a different filesystem")
        source = _mount_unescape(filesystem[1])
        _check_filesystem_uuid(source, expected_uuid, device)
        status.update(device=device, source=source, filesystem=filesystem[0], mount_id=fields[0])
    except Exception as exc:
        status.update(ok=False, reason=f"External recording storage unavailable: {exc}")
    return status


def require_storage_mount(output: Path) -> dict[str, Any]:
    """Call before any mkdir or worker launch targeting recording storage."""
    status = storage_mount_status(output)
    if not status["ok"]:
        raise RuntimeError(status["reason"])
    return status


def read_small_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    if path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
        raise RuntimeError(f"unsafe/oversized metadata: {path.name}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError(f"metadata is not an object: {path.name}")
    return value


def directory_bytes(root: Path) -> int:
    """Stat payload sizes, never decode images, read bags, or follow symlinks."""
    if not root.exists():
        return 0
    if root.is_symlink():
        raise RuntimeError("recording directory may not be a symlink")
    total = 0
    for parent, directories, files in os.walk(root, followlinks=False):
        for name in directories:
            if (Path(parent) / name).is_symlink():
                raise RuntimeError("recording contains a symlink directory")
        for name in files:
            path = Path(parent) / name
            try:
                stat = path.lstat()
            except FileNotFoundError:  # an authorized cleanup can race telemetry
                continue
            if path.is_symlink():
                raise RuntimeError("recording contains a symlink file")
            total += stat.st_size
    return total


@dataclass(frozen=True)
class DiskPolicy:
    reserve_bytes: int = 20 * GB
    stop_free_bytes: int = 22 * GB
    resume_free_bytes: int = 25 * GB
    max_backlog_bytes: int = 50 * GB
    max_session_bytes: int = 0  # opt-in; do not truncate a long task solely by run size
    forecast_seconds: float = 30.0
    disk_only: bool = False

    @property
    def resume_backlog_bytes(self) -> int:
        """Hysteresis only for backlog locks; raw cleanup remains receipt-gated."""
        return self.max_backlog_bytes * 70 // 100

    def __post_init__(self) -> None:
        if not (0 < self.reserve_bytes < self.stop_free_bytes < self.resume_free_bytes):
            raise ValueError("require 0 < reserve < stop < resume")
        if self.max_backlog_bytes <= 0 or self.max_session_bytes < 0 or self.forecast_seconds <= 0:
            raise ValueError("recording limits must be positive")


def retained_locally(row: dict[str, Any]) -> bool:
    """Explicit local retention is not a stalled return; bytes still use disk."""
    status = row.get("return_status") or {}
    return (isinstance(status, dict) and status.get("state") == "local_only" and
            status.get("automatic_return") is False and status.get("local_retention") is True)


class StorageGuard:
    """A low-space latch never starts a recording; it only admits a manual start."""
    def __init__(self, output: Path, robot_id: str, policy: DiskPolicy | None = None):
        self.output, self.robot_id = output, robot_id
        self.policy = policy or DiskPolicy()
        self.path = output / "_worker" / "recording_disk_guard.json"
        self.lock = threading.RLock()
        self.latch: dict[str, Any] = {}
        self.load_error = ""
        try:
            self.latch = read_small_json(self.path)
        except Exception as exc:
            self.load_error = str(exc)
        self.cached_history: list[dict[str, Any]] = []
        self.history_at = float("-inf")
        self.history_error = ""

    def history(self, force: bool = False) -> list[dict[str, Any]]:
        with self.lock:
            if not storage_mount_status(self.output)["ok"]:
                return []
            if not force and time.monotonic() - self.history_at < 5:
                return json.loads(json.dumps(self.cached_history))
            rows = []
            errors = []
            for path in sorted((self.output / self.robot_id).glob("*/*/episode.json"), reverse=True):
                session = path.parent
                try:
                    if session.is_symlink() or session.parent.is_symlink():
                        raise RuntimeError("symlink session")
                    episode = read_small_json(path)
                    status = read_small_json(session / "return_status.json")
                    raw_bytes = directory_bytes(session / "raw")
                    local_bytes = directory_bytes(session)
                    cleaned = status.get("state", status.get("status")) == "cleaned" and raw_bytes == 0
                    rows.append({"run_id": session.name, "session_dir": str(session),
                                 "started_at": episode.get("started_at"), "ended_at": episode.get("ended_at"),
                                 "instruction": episode.get("instruction", ""),
                                 "recording_status": episode.get("recording_status", "unknown"),
                                 "task_result": episode.get("task_result"),
                                 "task_success": episode.get("task_success"),
                                 "result_reason": episode.get("result_reason", ""),
                                 "termination_reason": episode.get("termination_reason", ""),
                                 "recorded_bytes": episode.get("recorded_bytes"),
                                 "local_bytes": local_bytes, "raw_bytes": raw_bytes,
                                 "local_ready": (session / "LOCAL_READY").is_file(),
                                 "return_status": status, "cleaned": cleaned})
                except Exception as exc:
                    errors.append(f"{session.name}: {exc}")
                    rows.append({"run_id": session.name, "session_dir": str(session),
                                 "recording_status": "unknown", "error": str(exc), "cleaned": False})
            self.cached_history, self.history_at = rows, time.monotonic()
            self.history_error = "; ".join(errors[:3])
            return json.loads(json.dumps(rows))

    def trip(self, reason: str, current_run_id: str = "", history: list[dict[str, Any]] | None = None) -> None:
        with self.lock:
            rows = history if history is not None else self.history(force=True)
            if (reason == "backlog_size_limit" and self.latch.get("latched") and
                    self.latch.get("reason") != "backlog_size_limit"):
                # A later backlog check must never relax a disk/error/unknown lock.
                reason = self.latch.get("reason", "unknown")
            pending = set() if self.policy.disk_only else set(self.latch.get("pending_run_ids", []))
            if not self.policy.disk_only:
                pending.update(row["run_id"] for row in rows if row.get("raw_bytes", 0) > 0
                               and not row.get("cleaned") and not retained_locally(row))
            if current_run_id:
                pending.add(current_run_id)
            self.latch = {"latched": True, "reason": reason, "pending_run_ids": sorted(pending),
                          "updated_at": time.time(), "schema_version": 1}
            try:
                require_storage_mount(self.output)
                atomic_json(self.path, self.latch)
            except (OSError, RuntimeError) as exc:
                self.load_error = f"cannot persist disk guard: {exc}"

    def inspect(self, *, force: bool = False, current_run_id: str = "", current_bytes: int = 0,
                rate_bytes_s: float = 0, recording: bool = False) -> dict[str, Any]:
        with self.lock:
            policy = self.policy
            mount_status = storage_mount_status(self.output)
            if not mount_status["ok"]:
                # Do not call trip(): its durable latch would write underneath
                # an absent mount and could fill the robot's system disk.
                return {**policy.__dict__, "resume_backlog_bytes": policy.resume_backlog_bytes,
                        "backlog_bytes": 0, "blocked": True,
                        "blocked_reason": mount_status["reason"], "latched": bool(self.latch.get("latched")),
                        "pending_run_ids": self.latch.get("pending_run_ids", []), "probe_ok": False,
                        "auto_stop_reason": "storage_mount_unavailable" if recording else "",
                        "available_bytes": None, "total_bytes": None, "used_bytes": None,
                        "external_storage": mount_status}
            rows = self.history(force)
            retained_bytes = sum(int(row.get("raw_bytes", 0)) for row in rows if retained_locally(row))
            backlog = sum(int(row.get("raw_bytes", 0)) for row in rows
                          if not row.get("cleaned") and not retained_locally(row))
            if current_run_id:
                previous_size = next((int(row.get("raw_bytes", 0)) for row in rows if row["run_id"] == current_run_id), 0)
                backlog += max(0, current_bytes - previous_size)
            result = {**policy.__dict__, "resume_backlog_bytes": policy.resume_backlog_bytes,
                      "backlog_bytes": backlog, "local_retained_bytes": retained_bytes, "blocked": False, "blocked_reason": "",
                      "latched": bool(self.latch.get("latched")), "pending_run_ids": self.latch.get("pending_run_ids", []),
                      "probe_ok": False, "auto_stop_reason": "", "available_bytes": None,
                      "total_bytes": None, "used_bytes": None, "external_storage": mount_status}
            try:
                usage = shutil.disk_usage(self.output)
                if usage.free < 0 or usage.total <= 0 or usage.free > usage.total:
                    raise RuntimeError("invalid disk usage")
                result.update(probe_ok=True, available_bytes=usage.free, total_bytes=usage.total, used_bytes=usage.used)
            except Exception as exc:
                result.update(blocked=True, blocked_reason=f"无法确认磁盘空间：{exc}", auto_stop_reason="disk_probe_failed" if recording else "")
                self.trip("disk_probe_failed", current_run_id, rows)
                return result
            reason = ""
            if (self.load_error or self.history_error) and not policy.disk_only:
                reason = "磁盘保护或历史状态读取异常：" + (self.load_error or self.history_error)
                result["auto_stop_reason"] = "disk_metadata_unreadable" if recording else ""
            elif recording:
                predicted = max(0, rate_bytes_s) * policy.forecast_seconds
                if usage.free <= policy.stop_free_bytes + predicted:
                    result["auto_stop_reason"] = "disk_low_space"
                elif policy.max_session_bytes and current_bytes + predicted >= policy.max_session_bytes:
                    result["auto_stop_reason"] = "session_size_limit"
                elif not policy.disk_only and backlog + predicted >= policy.max_backlog_bytes:
                    result["auto_stop_reason"] = "backlog_size_limit"
                if result["auto_stop_reason"]:
                    self.trip(result["auto_stop_reason"], current_run_id, rows)
                    reason = ("硬盘剩余空间低于安全停止阈值，已停止录制；恢复到 25 GB 以上后可继续"
                              if policy.disk_only else
                              "容量保护已触发，正在安全收尾；上传到 CPFS 并清理后才可再次开始")
            elif usage.free < policy.resume_free_bytes:
                if policy.disk_only:
                    reason = f"硬盘剩余空间不足 {policy.resume_free_bytes / GB:g} GB，暂不能开始录制"
                else:
                    self.trip("disk_low_space", "", rows)
            elif not policy.disk_only and backlog >= policy.max_backlog_bytes:
                self.trip("backlog_size_limit", "", rows)
            if self.latch.get("latched"):
                if policy.disk_only:
                    can_clear = not recording and usage.free >= policy.resume_free_bytes
                else:
                    indexed = {row["run_id"]: row for row in rows}
                    pending = self.latch.get("pending_run_ids", [])
                    all_cleaned = all(indexed.get(run, {}).get("cleaned") is True
                                      or retained_locally(indexed.get(run, {})) for run in pending)
                    if self.latch.get("reason") == "backlog_size_limit":
                        # Admit only a manual start after sufficient upload/cleanup
                        # headroom returns. This never deletes raw data or marks it
                        # cleaned; the return worker still requires a signed receipt.
                        recovered = (backlog <= policy.resume_backlog_bytes and
                                     all(run in indexed for run in pending))
                    else:
                        recovered = all_cleaned and backlog < policy.max_backlog_bytes
                    can_clear = (not recording and not self.load_error and not self.history_error and
                                 usage.free >= policy.resume_free_bytes and recovered)
                if can_clear:
                    self.latch = {"latched": False, "pending_run_ids": [], "updated_at": time.time(), "schema_version": 1}
                    try:
                        atomic_json(self.path, self.latch)
                    except OSError as exc:
                        self.load_error = str(exc)
                        self.latch["latched"] = True
                if self.latch.get("latched"):
                    if self.latch.get("reason") == "backlog_size_limit":
                        reason = reason or (f"回传积压保护：需积压降至 {policy.resume_backlog_bytes / GB:g} GB 或以下，"
                                            f"且剩余至少 {policy.resume_free_bytes / GB:g} GB，才可手动开始新录制；"
                                            "未完成 CPFS 校验的原包仍保留")
                    else:
                        reason = reason or f"容量保护锁定：需剩余至少 {policy.resume_free_bytes / GB:g} GB，并等待触发保护时的录制完成 CPFS 校验及机器人端清理"
            if not policy.disk_only and any(row.get("recording_status") == "awaiting_result" for row in rows):
                reason = reason or "上一条录制已安全停止，请先补充任务结果并完成录制"
            result.update(blocked=bool(reason), blocked_reason=reason, latched=bool(self.latch.get("latched")),
                          pending_run_ids=self.latch.get("pending_run_ids", []))
            return result
