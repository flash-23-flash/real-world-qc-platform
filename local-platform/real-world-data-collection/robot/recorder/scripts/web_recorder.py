#!/usr/bin/env python3
"""Original recorder UI/API, with durable completed sessions and return worker."""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from recorder_runtime import (CameraDownsampler, ReturnWorker, SessionLease, atomic_json, atomic_text,
                              build_downsample_commands, inspect_bag, signal_process)
from recorder_storage import DiskPolicy, GB, StorageGuard, directory_bytes, read_small_json, storage_mount_status
from recorder_topics import GROUPS, NAVIGATION_GROUPS, build_catalog, validate_selection
from collection_tasks import canonical_plan, generate_plan, operator_name as validate_operator_name
from control_events import capture as capture_control_audit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config" / "rec.conf"
DEFAULT_CAMERA_DOWNSAMPLE = ROOT / "config" / "camera_downsample.json"
DEFAULT_TASK = ROOT / "config" / "pick_trash_distribute.json"
DEFAULT_STATIC = ROOT / "static"
DEFAULT_OUTPUT = Path(os.environ.get("VLN_RECORD_OUTPUT", str(Path.home() / "flash/recordings_auto")))
DEFAULT_ROBOT_ID = os.environ.get("VLN_ROBOT_ID", "ex001_robot7")
META_TOPICS = {"/instruction_data", "/distribute_data", "/diversity_data"}
TASK_SKIP_KEYS = {"mode", "task", "instructions", "data_quantity", "change_frequency"}
BLOCK_RE = re.compile(
    r"(?:topics|gripper_only_topics)\s*\{([^}]+)\}",
    re.MULTILINE,
)


def topic_kind(name: str) -> str:
    """command = 下发给控制器的目标；data = 传感器/本体状态；meta = 任务语言。"""
    if name in META_TOPICS:
        return "meta"
    if (
        name.endswith("/commands")
        or name.endswith("cmd_vel")
        or name.endswith("pose_cmd")
        or name.endswith("joint_trajectory")
        or name.startswith("/x2robot/action/")
        or name.endswith("/action_chunk")
        or "/controller/" in name
    ):
        return "command"
    return "data"


def load_task_config(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def sample_diversity(cfg: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, options in cfg.items():
        if key in TASK_SKIP_KEYS or not isinstance(options, dict):
            continue
        names = [str(name) for name in options]
        if not names:
            continue
        weights = [max(float(options[name]), 0.0) for name in names]
        if sum(weights) <= 0:
            out[key] = names[0]
        else:
            out[key] = random.choices(names, weights=weights, k=1)[0]
    return out


def clean_steps(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        lines = raw.splitlines()
    else:
        lines = list(raw)
    return [str(item).strip() for item in lines if str(item).strip()]


def clean_instruction(value: Any) -> tuple[str, str]:
    text = str(value or "").strip()
    if text and not text.strip("?？\ufffd \t\r\n"):
        return "", "原任务指令只有问号/替代字符，无法还原，请重新输入本次真实任务指令。"
    if "\ufffd" in text:
        return text, "任务指令含编码替代字符，请核对后重新输入。"
    return text, ""


def validate_result(task_success: bool | None, task_result: str | None, reason: str) -> tuple[str, bool | None, str]:
    if task_success is not None and not isinstance(task_success, bool):
        raise RuntimeError("task_success 只能为 true、false 或 null")
    result = task_result or ("success" if task_success is True else "failure" if task_success is False else "")
    if result not in {"success", "failure", "partial", "unknown"}:
        raise RuntimeError("完成录制前请选择本次任务结果：成功、失败、部分完成或无法判断")
    reason = str(reason or "").strip()
    if result != "success" and not reason:
        raise RuntimeError("非成功结果请填写原因，避免将任务失败与录制故障混淆")
    if len(reason) > 4000:
        raise RuntimeError("任务结果说明不能超过 4000 个字符")
    success = True if result == "success" else False if result in {"failure", "partial"} else None
    if task_success is not None and success is not task_success:
        raise RuntimeError("task_success 与 task_result 不一致")
    return result, success, reason


class TaskPublisher:
    """Publish instruction / distribute / diversity while the bag is recording."""

    def __init__(self) -> None:
        self.context: Any = None
        self.node: Any = None
        self.executor: Any = None
        self.thread: threading.Thread | None = None
        self.pubs: dict[str, Any] = {}

    def start(self) -> None:
        import rclpy
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.node import Node
        from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy
        from std_msgs.msg import String

        qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE, history=HistoryPolicy.KEEP_LAST)
        self.context = rclpy.Context()
        rclpy.init(context=self.context)
        self.node = Node("pi05_web_task_pub", context=self.context)
        self.pubs = {
            "instruction": self.node.create_publisher(String, "/instruction_data", qos),
            "distribute": self.node.create_publisher(String, "/distribute_data", qos),
            "diversity": self.node.create_publisher(String, "/diversity_data", qos),
        }
        self.executor = SingleThreadedExecutor(context=self.context)
        self.executor.add_node(self.node)
        self.thread = threading.Thread(target=self.executor.spin, daemon=True)
        self.thread.start()

    def publish(self, kind: str, text: str) -> None:
        from std_msgs.msg import String

        msg = String()
        msg.data = text
        self.pubs[kind].publish(msg)

    def stop(self) -> None:
        import rclpy

        executor = self.executor
        node = self.node
        context = self.context
        thread = self.thread
        self.executor = None
        self.node = None
        self.context = None
        self.thread = None
        self.pubs = {}
        if executor is not None:
            try:
                executor.shutdown()
            except Exception:
                pass
        if thread is not None:
            thread.join(timeout=2)
        if node is not None:
            try:
                node.destroy_node()
            except Exception:
                pass
        if context is not None:
            try:
                rclpy.shutdown(context=context)
            except Exception:
                pass


def parse_topics(config_text: str) -> list[dict[str, Any]]:
    config_text = re.sub(r"(?m)#.*$", "", config_text)
    topics: list[dict[str, Any]] = []
    seen: set[str] = set()
    for body in BLOCK_RE.findall(config_text):
        name_m = re.search(r'topic:\s*"([^"]+)"', body)
        type_m = re.search(r'type:\s*"([^"]+)"', body)
        if not name_m:
            continue
        name = name_m.group(1)
        if name in seen:
            continue
        seen.add(name)
        topics.append(
            {
                "topic": name,
                "type": type_m.group(1) if type_m else "auto",
                "required": re.search(r"disable_validation\s*:\s*true\b", body) is None,
                "kind": topic_kind(name),
            }
        )
    return topics


def camera_commands_for_topics(config: dict[str, Any], topics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only launch derived cameras explicitly selected by this recorder profile.

    Default EX001 and EX002 profiles record driver topics directly. The optional
    EX001 10 Hz profile selects derived names; it alone needs these ROS nodes.
    """
    names = {topic['topic'] for topic in topics}
    selected = dict(config)
    selected['cameras'] = [camera for camera in config.get('cameras', []) if camera.get('out') in names]
    return build_downsample_commands(selected)


def load_ros_env() -> dict[str, str]:
    env = os.environ.copy()
    if shutil.which("ros2", path=env.get("PATH", "")):
        return env
    for setup in (
        "/opt/ros/jazzy/setup.bash",
        "/opt/ros/humble/setup.bash",
        "/opt/ros/iron/setup.bash",
    ):
        if not Path(setup).is_file():
            continue
        out = subprocess.check_output(
            ["bash", "-c", f"set -a; source '{setup}'; env -0"],
            stderr=subprocess.DEVNULL,
        )
        parsed: dict[str, str] = {}
        for item in out.split(b"\0"):
            if not item or b"=" not in item:
                continue
            key, value = item.split(b"=", 1)
            parsed[key.decode()] = value.decode(errors="replace")
        return parsed
    return env


def verify_all_rclpy(
    topics: list[dict[str, Any]],
    on_ok: Any | None = None,
    timeout_data: float = 3.0,
    timeout_cmd: float = 0.8,
) -> dict[str, dict[str, Any]]:
    """Subscribe to all topics in one process instead of spawning ros2 echo per topic."""
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.node import Node
    from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy
    from rosidl_runtime_py.utilities import get_message

    qos_be = QoSProfile(
        depth=1,
        reliability=ReliabilityPolicy.BEST_EFFORT,
        durability=DurabilityPolicy.VOLATILE,
        history=HistoryPolicy.KEEP_LAST,
    )
    qos_rel = QoSProfile(
        depth=1,
        reliability=ReliabilityPolicy.RELIABLE,
        durability=DurabilityPolicy.VOLATILE,
        history=HistoryPolicy.KEEP_LAST,
    )

    results: dict[str, dict[str, Any]] = {
        t["topic"]: {"status": "timeout", "detail": "等待消息超时"} for t in topics
    }
    received: dict[str, str] = {}
    context = rclpy.Context()
    rclpy.init(context=context)
    node = Node("pi05_web_topic_check", context=context)
    executor = SingleThreadedExecutor(context=context)
    executor.add_node(node)
    subs = []

    def make_cb(name: str, qos_name: str):
        def _cb(_msg: Any) -> None:
            if name in received:
                return
            received[name] = qos_name
            results[name].update(status="ok", detail=f"已收到消息（{qos_name}）")
            if on_ok:
                on_ok(name, results[name])

        return _cb

    try:
        # Discover actual ROS types, including optional site-specific topics.
        discovery_end = time.monotonic() + 0.5
        while time.monotonic() < discovery_end:
            executor.spin_once(timeout_sec=0.05)
        graph = dict(node.get_topic_names_and_types())
        # Selection is explicit. Never append discovered arm controllers here.
        for t in topics:
            name, typ = t["topic"], t["type"]
            actual_types = graph.get(name, [])
            results[name]["present"] = bool(actual_types)
            if not actual_types:
                results[name].update(status="missing", detail="当前 ROS 图中不存在；可选话题不阻止录制")
                continue
            if len(actual_types) != 1 or (typ not in {"auto", "UNKNOWN", ""} and typ not in actual_types):
                results[name].update(status="error", detail=f"实际类型不匹配: {actual_types}")
                continue
            typ = actual_types[0]
            results[name]["type"] = typ
            try:
                msg_cls = get_message(typ)
            except Exception as exc:
                results[name] = {"status": "error", "detail": f"无法加载类型 {typ}: {exc}"}
                continue
            for qos, qos_name in ((qos_be, "best_effort"), (qos_rel, "reliable")):
                subs.append(node.create_subscription(msg_cls, name, make_cb(name, qos_name), qos))

        required = [t["topic"] for t in topics if t.get("required") and results[t["topic"]]["status"] != "error"]
        optional = [t["topic"] for t in topics if not t.get("required") and results[t["topic"]]["status"] != "error"]
        start = time.monotonic()
        while time.monotonic() - start < timeout_data:
            executor.spin_once(timeout_sec=0.05)
            if all(n in received for n in required):
                break
        extra_end = time.monotonic() + timeout_cmd
        while time.monotonic() < extra_end:
            if all(n in received for n in optional):
                break
            executor.spin_once(timeout_sec=0.05)
    finally:
        for sub in subs:
            node.destroy_subscription(sub)
        executor.remove_node(node)
        node.destroy_node()
        executor.shutdown()
        rclpy.shutdown(context=context)
    return results


class RecorderApp:
    BUSY = {"verifying", "starting", "recording", "stopping", "packing", "awaiting_result"}

    def __init__(self, config_path: Path, output_dir: Path, static_dir: Path, task_path: Path,
                 robot_id: str = DEFAULT_ROBOT_ID, storage: str = "mcap", pack_tar: bool = False,
                 disk_policy: DiskPolicy | None = None, all_topics: bool = False):
        self.config_path, self.static_dir = config_path, static_dir
        self.output_dir = output_dir.resolve()
        self.task_cfg = load_task_config(task_path)
        self.robot_id = re.sub(r"[^A-Za-z0-9_-]+", "_", robot_id) or DEFAULT_ROBOT_ID
        self.storage, self.pack_tar = storage, pack_tar
        self.all_topics = all_topics
        self.selected_groups = [group["id"] for group in GROUPS] if all_topics else list(NAVIGATION_GROUPS)
        self.duration_seconds = 0.0
        self.selection_revision = 0
        if self.pack_tar:
            raise ValueError("raw-first 自动回传禁止重复打包 tar，以免磁盘同时保存两份原始数据")
        # Keep UI available when the disk is absent without creating output on rootfs.
        if storage_mount_status(self.output_dir)["ok"]:
            self.output_dir.mkdir(parents=True, exist_ok=True)
        self.storage_guard = StorageGuard(self.output_dir, self.robot_id, disk_policy)
        self.lock = threading.RLock()
        self.operation_lock = threading.RLock()
        self.env = load_ros_env()
        self.state: dict[str, Any] = self._idle_state("idle")
        self.record_proc: subprocess.Popen | None = None
        self.task_pub: TaskPublisher | None = None
        self.return_worker: ReturnWorker | None = None
        self.camera_downsampler: CameraDownsampler | None = None
        self.session: Path | None = None
        self.episode: dict[str, Any] = {}
        self.closing = False
        self.session_lease: SessionLease | None = None
        self.monitor_stop = threading.Event()
        self.monitor_thread: threading.Thread | None = None
        self.record_started_mono = 0.0
        self.rate_sample_at = 0.0
        self.rate_sample_bytes = 0
        self.record_metrics = {"bytes": 0, "duration_s": 0.0, "rate_bytes_s": 0.0, "active": False}
        self._restore_pending_result()

    def _idle_state(self, phase: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        instruction, warning = clean_instruction(self.task_cfg.get("task"))
        data = {
            "phase": phase, "error": "", "bag_dir": "", "session_dir": "",
            "tar_path": "", "started_at": "",
            "topics": [{**t, "status": "pending" if t["selected"] else "excluded", "detail": ""}
                       for t in build_catalog(parse_topics(self.config_path.read_text(encoding="utf-8")), self.selected_groups)],
            "instruction": instruction, "instruction_warning": warning,
            "steps": clean_steps(self.task_cfg.get("instructions")),
            "diversity": sample_diversity(self.task_cfg),
            "quantity": self.task_cfg.get("data_quantity"),
            "change_frequency": self.task_cfg.get("change_frequency") or {},
            "step_index": -1, "step_open": False, "step_events": [],
            "task_result": None, "result_reason": "", "pending_result": False, "stop_reason": "",
        }
        data.update(extra or {})
        return data

    def _restore_pending_result(self) -> None:
        rows = self.storage_guard.history(force=True)
        pending = [row for row in rows if row.get("recording_status") == "awaiting_result"]
        if not pending:
            return
        if len(pending) != 1:
            self.state.update(phase="error", error="发现多条待补充结果的录制，请管理员处理；未启动任何录制")
            return
        session = Path(pending[0]["session_dir"])
        self.episode = read_small_json(session / "episode.json")
        saved_selection = self.episode.get("topic_selection", {})
        if saved_selection:
            self.selected_groups, self.duration_seconds = validate_selection(saved_selection["groups"], saved_selection.get("duration_seconds", 0))
            self.all_topics = saved_selection.get("mode") == "all"
            self.state["topics"] = build_catalog(self.episode.get("topics", []), self.selected_groups)
        self.session_lease = SessionLease(session)
        self.session_lease.acquire()
        self.session = session
        self.state.update(phase="awaiting_result", pending_result=True, session_dir=str(session),
                          run_id=session.name, bag_dir=str(session / "raw/bag"),
                          instruction=self.episode.get("instruction", ""), steps=self.episode.get("steps", []),
                          operator_name=self.episode.get("operator_name", ""),
                          collection_task=self.episode.get("collection_task"),
                          started_at=self.episode.get("started_at", ""),
                          stop_reason=self.episode.get("termination_reason", ""))
        try:
            duration = (datetime.fromisoformat(self.episode["ended_at"]) - datetime.fromisoformat(self.episode["started_at"])).total_seconds()
            self.record_metrics["duration_s"] = max(0, duration)
        except (KeyError, TypeError, ValueError):
            pass

    def start_monitor(self) -> None:
        if self.monitor_thread is None:
            self.monitor_thread = threading.Thread(target=self._monitor_storage, name="recording-disk-guard", daemon=True)
            self.monitor_thread.start()

    def _monitor_storage(self) -> None:
        while not self.monitor_stop.wait(1):
            try:
                self._monitor_once()
            except Exception as exc:
                with self.operation_lock:
                    if self.state["phase"] == "recording":
                        self.storage_guard.trip("disk_monitor_error", self.state.get("run_id", ""))
                        self._finish("protected", stop_reason="disk_monitor_error")
                    else:
                        with self.lock:
                            self.state["disk_warning"] = str(exc)

    def _monitor_once(self) -> None:
        telemetry = self._storage_telemetry()
        reason = telemetry["disk"].get("auto_stop_reason")
        if not reason and self.duration_seconds > 0 and telemetry["recording"]["active"] and time.monotonic() - self.record_started_mono >= self.duration_seconds:
            reason = "duration_limit"
        if reason:
            with self.operation_lock:
                if self.state["phase"] == "recording":
                    self._finish("protected", stop_reason=reason)

    def apply_selection(self, groups: Any, duration_seconds: Any = 0) -> dict[str, Any]:
        groups, duration = validate_selection(groups, duration_seconds)
        with self.operation_lock, self.lock:
            if self.closing or self.state["phase"] in self.BUSY or self.record_proc is not None:
                raise RuntimeError("校验或录制期间不能修改话题分类或定时")
            catalog = build_catalog(parse_topics(self.config_path.read_text(encoding="utf-8")), groups)
            if not any(row["selected"] and row["kind"] != "meta" for row in catalog):
                raise RuntimeError("至少选择一个配置中的传感器或状态话题，不能仅录任务元数据")
            self.selected_groups, self.duration_seconds = groups, duration
            self.all_topics = False
            self.selection_revision += 1
            self.state.update(phase="idle", error="", topics=[{**row, "status": "pending" if row["selected"] else "excluded", "detail": ""} for row in catalog])
        return self.snapshot()

    def selection_snapshot(self) -> dict[str, Any]:
        return {"schema_version": 1, "groups": list(self.selected_groups), "duration_seconds": self.duration_seconds,
                "mode": "all" if self.all_topics else "selected", "revision": self.selection_revision,
                "selected_topics": [row["topic"] for row in self.state["topics"] if row.get("selected")]}

    def _storage_telemetry(self, force: bool = False) -> dict[str, Any]:
        with self.lock:
            active = self.state["phase"] == "recording" and self.record_proc is not None
            session, run_id = self.session, self.state.get("run_id", "")
            sample_at = time.monotonic()
            if session is not None and (force or sample_at - self.rate_sample_at >= 0.8):
                size = directory_bytes(session / "raw")
                elapsed = sample_at - self.rate_sample_at
                rate = max(0, size - self.rate_sample_bytes) / elapsed if active and self.rate_sample_at and elapsed > 0 else 0.0
                duration = max(0, sample_at - self.record_started_mono) if active and self.record_started_mono else self.record_metrics["duration_s"]
                self.record_metrics = {"bytes": size, "duration_s": duration, "rate_bytes_s": rate, "active": active}
                self.rate_sample_at, self.rate_sample_bytes = sample_at, size
            metrics = dict(self.record_metrics)
            metrics["active"] = active
        disk = self.storage_guard.inspect(force=force, current_run_id=run_id,
                                          current_bytes=metrics["bytes"], rate_bytes_s=metrics["rate_bytes_s"], recording=active)
        return {"disk": disk, "recording": metrics}

    def history(self) -> dict[str, Any]:
        try:
            telemetry = self._storage_telemetry()
        except Exception as exc:
            telemetry = {"disk": {"blocked": True, "probe_ok": False, "blocked_reason": str(exc)}}
        return {"robot_id": self.robot_id, "output_root": str(self.output_dir),
                "sessions": self.storage_guard.history(), "disk": telemetry["disk"],
                "updated_at": datetime.now(timezone.utc).isoformat()}

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            state = json.loads(json.dumps(self.state))
            state["robot_id"] = self.robot_id
            state["output_root"] = str(self.output_dir)
            state["selection"] = self.selection_snapshot()
            state["topic_groups"] = GROUPS
            session = self.session
        result: dict[str, Any] = {"status": "idle"}
        if session is not None:
            try:
                path = session / "return_status.json"
                if path.is_file():
                    result = json.loads(path.read_text(encoding="utf-8"))
                elif (session / "LOCAL_READY").is_file():
                    result = {"status": "queued"}
                elif state["phase"] == "recording":
                    result = {"status": "recording"}
                elif state["phase"] in {"error", "aborted", "interrupted"}:
                    result = {"status": "failed", "error": state.get("error") or state["phase"]}
                result["session_dir"] = str(session)
            except (OSError, ValueError, TypeError):
                result = {"status": "unknown", "error": "return status temporarily unreadable"}
        state["return_status"] = result
        state["return_worker"] = self.return_worker.snapshot() if self.return_worker else {"enabled": False}
        state["camera_downsampler"] = self.camera_downsampler.snapshot() if self.camera_downsampler else {"enabled": False}
        try:
            state.update(self._storage_telemetry())
        except Exception as exc:
            state.update(disk={"blocked": True, "probe_ok": False, "blocked_reason": str(exc)}, recording=dict(self.record_metrics))
        return state

    def start_verify(self) -> dict[str, Any]:
        with self.operation_lock, self.lock:
            if self.closing or self.state["phase"] in self.BUSY or self.record_proc is not None:
                raise RuntimeError(f"当前状态不能校验: {self.state['phase']}")
            keep = {key: self.state.get(key) for key in
                    ("instruction", "steps", "diversity", "quantity", "change_frequency")}
            self.state = self._idle_state("verifying", keep)
        threading.Thread(target=self._verify_worker, daemon=True).start()
        return self.snapshot()

    def _verify_worker(self) -> None:
        if not shutil.which("ros2", path=self.env.get("PATH", "")):
            with self.lock:
                self.state.update(phase="error", error="找不到 ros2，请 source ROS 环境后启动服务")
            return
        rows = self.snapshot()["topics"]

        def on_ok(name: str, result: dict[str, Any]) -> None:
            with self.lock:
                for row in self.state["topics"]:
                    if row["topic"] == name:
                        row.update(result)
        try:
            results = verify_all_rclpy([r for r in rows if r["kind"] != "meta" and r.get("selected")], on_ok=on_ok)
        except Exception as exc:
            with self.lock:
                self.state.update(phase="error", error=f"校验失败: {exc}")
            return
        with self.lock:
            configured = {row["topic"] for row in self.state["topics"]}
            for name, result in results.items():
                if name not in configured:
                    self.state["topics"].append({"topic": name, "type": result.get("type", "auto"),
                                                 "required": False, "kind": "command", **result})
            for row in self.state["topics"]:
                if row["topic"] in results:
                    row.update(results[row["topic"]])
            required_ok = all(r["status"] == "ok" for r in self.state["topics"]
                              if r["required"] and r["kind"] != "meta" and r.get("selected"))
            self.state["phase"] = "verified" if required_ok else "verify_failed"
            self.state["error"] = "" if required_ok else "必选话题未收到消息，不能开始录制"

    def _set_task(self, instruction: Any, steps: Any, diversity: Any) -> None:
        if instruction is not None:
            self.state["instruction"], self.state["instruction_warning"] = clean_instruction(instruction)
            if len(self.state["instruction"]) > 16000:
                raise RuntimeError("任务指令不能超过 16000 个字符")
        if steps is not None:
            self.state["steps"] = clean_steps(steps)
        if diversity is not None:
            if not isinstance(diversity, dict):
                raise RuntimeError("diversity 必须是对象")
            self.state["diversity"] = {str(k): str(v) for k, v in diversity.items()}

    def apply_task(self, instruction: Any = None, steps: Any = None,
                   diversity: Any = None) -> dict[str, Any]:
        with self.operation_lock, self.lock:
            if self.state["phase"] in self.BUSY:
                raise RuntimeError(f"当前状态不能改任务: {self.state['phase']}")
            self._set_task(instruction, steps, diversity)
        return self.snapshot()

    def resample_diversity(self) -> dict[str, Any]:
        with self.operation_lock, self.lock:
            if self.state["phase"] in self.BUSY:
                raise RuntimeError(f"当前状态不能重新抽样: {self.state['phase']}")
            self.state["diversity"] = sample_diversity(self.task_cfg)
        return self.snapshot()

    def _event(self, event: str, **values: Any) -> None:
        if self.session is None:
            return
        wall_ns = time.time_ns()
        timestamp_ns, source = wall_ns, "system"
        if self.task_pub is not None and self.task_pub.node is not None:
            timestamp_ns = int(self.task_pub.node.get_clock().now().nanoseconds)
            source = "ros"
        record = {"event": event, "type": event, "timestamp_ns": timestamp_ns,
                  "bag_timestamp_ns": timestamp_ns, "wall_timestamp_ns": wall_ns,
                  "clock_source": source, **values}
        with (self.session / "events.jsonl").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def _save_episode(self) -> None:
        if self.session is not None:
            atomic_json(self.session / "episode.json", self.episode)

    def _stop_task_pub(self) -> None:
        pub, self.task_pub = self.task_pub, None
        if pub is not None:
            pub.stop()

    def _publish_task_marks(self) -> None:
        pub = TaskPublisher()
        self.task_pub = pub
        pub.start()
        time.sleep(0.5)
        instruction, steps = self.state["instruction"], self.state["steps"]
        diversity = self.state.get("diversity") or {}
        pub.publish("instruction", instruction)
        self._event("instruction", instruction=instruction)
        events = [f"instruction:{instruction}"]
        if diversity:
            pub.publish("diversity", json.dumps(diversity, ensure_ascii=False))
            self._event("diversity", diversity=diversity)
            events.append("diversity")
        if steps:
            pub.publish("distribute", steps[0] + "0")
            self._event("stage_start", stage_index=0, step_index=0, stage_name=steps[0])
            events.append(steps[0] + "0")
        with self.lock:
            self.state.update(step_index=0 if steps else -1, step_open=bool(steps), step_events=events)

    def start_record(self, bag_name: str = "", instruction: Any = None,
                     steps: Any = None, diversity: Any = None, *,
                     operator_name: Any = None, collection_task: Any = None) -> dict[str, Any]:
        with self.operation_lock:
            with self.lock:
                if self.closing or self.state["phase"] != "verified":
                    raise RuntimeError("请先完成必选话题校验")
                if self.record_proc is not None:
                    raise RuntimeError("已经在录制")
                collection = {}
                if collection_task is not None:
                    name = validate_operator_name(operator_name)
                    plan = canonical_plan(collection_task, require_dagger_reason=True)
                    instruction, steps = plan["instruction"], []
                    diversity = plan["dimensions"]
                    bag_name = "nav" if plan["category"] == "navigation" else plan["action"]
                    collection = {"operator_name": name, "task_category": plan["category"],
                                  "task_type": plan["task_type"], "collection_task": plan}
                    if plan["category"] == "dagger":
                        collection.update(dagger_reason=plan["dagger_reason"],
                                          dagger_reason_label=plan["dagger_reason_label"])
                self._set_task(instruction, steps, diversity)
                if (collection.get("task_category") != "dagger"
                        and (not self.state["instruction"] or self.state.get("instruction_warning"))):
                    raise RuntimeError(self.state.get("instruction_warning") or "请填写本次真实任务指令")
                admission = self.storage_guard.inspect(force=True)
                if admission["blocked"] or not admission["probe_ok"]:
                    raise RuntimeError(admission["blocked_reason"] or "磁盘保护不允许开始录制")
                stamp = datetime.now()
                label = re.sub(r"[^A-Za-z0-9._-]+", "_", bag_name.strip()).strip("._")[:80] or "rec"
                run_id = f"{label}_{stamp:%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:8]}"
                session = self.output_dir / self.robot_id / stamp.strftime("%Y-%m-%d") / run_id
                (session / "raw").mkdir(parents=True, exist_ok=False)
                lease = SessionLease(session)
                lease.acquire()
                self.session_lease = lease
                bag_dir = session / "raw" / "bag"
                self.session = session
                self.state.update(phase="starting", session_dir=str(session), run_id=run_id,
                                  bag_dir=str(bag_dir), tar_path="", error="", step_index=-1,
                                  step_open=False, step_events=[], started_at=datetime.now(timezone.utc).isoformat(),
                                  task_result=None, result_reason="", pending_result=False, stop_reason="")
                self.state.update(operator_name=collection.get("operator_name", ""),
                                  collection_task=collection.get("collection_task"))
                self.rate_sample_at = time.monotonic()
                self.rate_sample_bytes = 0
                self.record_started_mono = self.rate_sample_at
                self.record_metrics = {"bytes": 0, "duration_s": 0.0, "rate_bytes_s": 0.0, "active": False}
                topics = [r for r in self.state["topics"] if r.get("selected") and r.get("status") != "error"
                          and (r["type"] not in {"auto", "UNKNOWN", ""} or r.get("present") or r.get("status") == "ok")]
                self.episode = {
                    "schema_version": "vln-realworld-0.2", "episode_id": run_id, "run_id": run_id,
                    "robot_id": self.robot_id, "record_type": "teleop", "task_type": "MobileManipulation",
                    "instruction": self.state["instruction"], "steps": list(self.state["steps"]),
                    "stages": [{"stage_index": i, "name": name} for i, name in enumerate(self.state["steps"])],
                    "diversity": self.state.get("diversity", {}), "started_at": self.state["started_at"],
                    "recording_status": "recording", "task_success": None, "success": None,
                    "task_result": None, "result_reason": "", "return_contract": "vln-raw-first-1",
                    "disk_policy": self.storage_guard.policy.__dict__, "all_topics": self.all_topics,
                    "topic_selection": self.selection_snapshot(), "duration_limit_seconds": self.duration_seconds,
                    "termination_reason": "running", "storage_id": self.storage,
                    "bag_dir": "raw/bag", "topics": topics, "quality_flags": [],
                    **collection,
                }
            try:
                self._save_episode()
                self._event("record_start", instruction=self.state["instruction"], **collection)
                atomic_json(session / "recording_command.json", {"storage": self.storage, "topics": topics,
                                                                 "all_topics": self.all_topics, "topic_selection": self.selection_snapshot()})
                cmd = ["ros2", "bag", "record", "-s", self.storage, "-o", str(bag_dir),
                       *(["-a"] if self.all_topics else [r["topic"] for r in topics])]
                with (session / "recorder.log").open("ab", buffering=0) as log:
                    self.record_proc = subprocess.Popen(
                        cmd, env=self.env, stdin=subprocess.DEVNULL, stdout=log,
                        stderr=subprocess.STDOUT, start_new_session=True)
                time.sleep(0.6)
                if self.record_proc.poll() is not None:
                    raise RuntimeError(f"ros2 bag 启动失败，见 {session / 'recorder.log'}；可显式 --storage sqlite3")
                self._publish_task_marks()
                if self.record_proc.poll() is not None:
                    raise RuntimeError("ros2 bag 在发布任务标记时退出")
                with self.lock:
                    self.state["phase"] = "recording"
                self.storage_guard.history_at = float("-inf")
                threading.Thread(target=self._watch_bag, args=(self.record_proc,),
                                 name="bag-exit-monitor", daemon=True).start()
            except Exception as exc:
                self._fail_session(str(exc))
            return self.snapshot()

    def _watch_bag(self, proc: subprocess.Popen) -> None:
        proc.wait()
        with self.operation_lock:
            if self.record_proc is proc and self.state["phase"] == "recording":
                self._fail_session(f"ros2 bag 提前退出 (exit={proc.returncode})")

    def advance_step(self) -> dict[str, Any]:
        with self.operation_lock, self.lock:
            if self.state["phase"] != "recording" or self.task_pub is None:
                raise RuntimeError("只有录制中才能打点子任务")
            steps = list(self.state["steps"])
            idx = int(self.state.get("step_index", -1))
            if idx < 0 or idx >= len(steps):
                raise RuntimeError("子任务已经全部完成，可以完成录制")
            if self.state["step_open"]:
                self.task_pub.publish("distribute", steps[idx] + "1")
                self._event("stage_end", stage_index=idx, step_index=idx,
                            stage_name=steps[idx], outcome="completed")
                self.state["step_events"].append(steps[idx] + "1")
                self.state["step_open"] = False
            if idx + 1 < len(steps):
                nxt = steps[idx + 1]
                self.task_pub.publish("distribute", nxt + "0")
                self._event("stage_start", stage_index=idx + 1, step_index=idx + 1, stage_name=nxt)
                self.state["step_events"].append(nxt + "0")
                self.state.update(step_index=idx + 1, step_open=True)
            else:
                self.state["step_index"] = len(steps)
        return self.snapshot()

    def _stop_bag_process(self, proc: subprocess.Popen) -> int:
        signal_process(proc, signal.SIGINT)
        try:
            # Large MCAP files on a shared USB disk need time to drain and close.
            # Keep the bounded failure path and closed-bag validation intact.
            result = proc.wait(timeout=300)
        except subprocess.TimeoutExpired:
            signal_process(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                signal_process(proc, signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)
                proc.wait(timeout=5)
            raise RuntimeError("ros2 bag 等待 300 秒仍未正常收尾，本段保留本地，不进入自动回传")
        if result not in (0, -signal.SIGINT, 128 + signal.SIGINT):
            raise RuntimeError(f"ros2 bag 非正常退出 (exit={result})，本段不进入自动回传")
        return result

    def _fail_session(self, message: str) -> None:
        proc = self.record_proc
        if proc is not None and proc.poll() is None:
            try:
                self._stop_bag_process(proc)
            except Exception as exc:
                message += f"; {exc}"
        if proc is None or proc.poll() is not None:
            self.record_proc = None
        self._stop_task_pub()
        self.episode.update(recording_status="failed", success=False, task_success=False,
                            termination_reason="recorder_error", error=message,
                            ended_at=datetime.now(timezone.utc).isoformat())
        self._save_episode()
        self._event("record_failed", error=message)
        if self.session_lease is not None:
            self.session_lease.release()
            self.session_lease = None
        with self.lock:
            self.state.update(phase="error", error=message)

    def _finish(self, outcome: str, task_success: bool | None = None, task_result: str | None = None,
                result_reason: str = "", stop_reason: str = "") -> dict[str, Any]:
        if outcome == "completed":
            task_result, task_success, result_reason = validate_result(task_success, task_result, result_reason)
        with self.operation_lock:
            with self.lock:
                if self.state["phase"] in {"done", "aborted", "interrupted"}:
                    if outcome == "completed" and self.state["phase"] == "done" and (
                        task_result != self.episode.get("task_result") or result_reason != self.episode.get("result_reason", "")
                    ):
                        raise RuntimeError("录制已提交回传，任务结果已冻结，不能修改")
                    return self.snapshot()
                pending = self.state["phase"] == "awaiting_result" and self.record_proc is None
                if pending and outcome != "completed":
                    raise RuntimeError("本段已经安全停止，请填写任务结果后完成录制")
                if not pending and (self.state["phase"] != "recording" or self.record_proc is None):
                    raise RuntimeError("当前没有正在进行的录制")
                proc = self.record_proc
                self.state["phase"] = "stopping"
            try:
                if not pending:
                    self._event("record_stop_requested", outcome=outcome, stop_reason=stop_reason)
                    exit_code = self._stop_bag_process(proc)
                    self.record_proc = None
                    self.record_metrics.update(active=False, duration_s=max(0, time.monotonic() - self.record_started_mono))
                    self._event("record_stop", outcome=outcome, recorder_exit_code=exit_code, stop_reason=stop_reason)
                    self._stop_task_pub()
                    self.episode["ended_at"] = datetime.now(timezone.utc).isoformat()
                if outcome not in {"completed", "protected"}:
                    self.episode.update(recording_status=outcome, success=False,
                                        task_success=False if outcome == "aborted" else None,
                                        termination_reason=outcome)
                    self._save_episode()
                    if self.session_lease is not None:
                        self.session_lease.release()
                        self.session_lease = None
                    with self.lock:
                        self.state.update(phase=outcome, error="", step_open=False)
                    return self.snapshot()
                bag = Path(self.state["bag_dir"])
                metadata = inspect_bag(bag)
                self.episode.update(recording_status="awaiting_result" if outcome == "protected" else "completed",
                                    success=task_success, task_success=task_success,
                                    task_result=task_result, result_reason=result_reason,
                                    termination_reason=stop_reason or self.state.get("stop_reason") or "operator_completed",
                                    bag_metadata=metadata, storage_id=metadata["storage_id"],
                                    storage_identifier=metadata["storage_id"])
                self.record_metrics["bytes"] = directory_bytes(self.session / "raw")
                self.episode["recorded_bytes"] = self.record_metrics["bytes"]
                try:
                    self.episode["control_audit"] = capture_control_audit(
                        os.environ.get("VLN_CONTROL_AUDIT_DIR", "/home/xr/logs/internnav_client_v2"),
                        self.episode["started_at"], self.episode["ended_at"],
                        self.robot_id, self.episode["run_id"])
                except (OSError, ValueError, TypeError) as exc:
                    self.episode["control_audit"] = {"schema_version": "vln-control-audit-1",
                        "robot_id": self.robot_id, "run_id": self.episode["run_id"],
                        "status": "unavailable", "reason": type(exc).__name__, "events": []}
                self._save_episode()
                if outcome == "protected":
                    self._event("record_safely_closed_awaiting_result", stop_reason=stop_reason)
                    with self.lock:
                        self.state.update(phase="awaiting_result", pending_result=True, stop_reason=stop_reason,
                                          task_result=None, result_reason="", step_open=False,
                                          error=("定时时长已到，录包已安全结束；请补充任务结果后点击完成录制" if stop_reason == "duration_limit" else "容量保护已安全结束录包，请补充任务结果后点击完成录制"))
                    self.storage_guard.history_at = float("-inf")
                    return self.snapshot()
                self._event("task_result", task_result=task_result, task_success=task_success, result_reason=result_reason)
                self._event("local_complete", storage_id=metadata["storage_id"])
                atomic_json(self.session / "LOCAL_READY",
                            {"schema_version": 1, "run_id": self.episode["run_id"],
                             "storage_id": metadata["storage_id"], "closed_at": self.episode["ended_at"],
                             "return_contract": "vln-raw-first-1"})
                if self.session_lease is not None:
                    self.session_lease.release()
                    self.session_lease = None
                with self.lock:
                    self.state.update(phase="done", error="", task_result=task_result, result_reason=result_reason,
                                      pending_result=False, step_open=False)
                self.storage_guard.history_at = float("-inf")
            except Exception as exc:
                self._fail_session(str(exc))
            return self.snapshot()

    def stop_record(self, task_success: bool | None = None, task_result: str | None = None,
                    result_reason: str = "") -> dict[str, Any]:
        return self._finish("completed", task_success, task_result, result_reason)

    def abort_record(self) -> dict[str, Any]:
        return self._finish("aborted")

    def shutdown(self) -> None:
        self.monitor_stop.set()
        if self.monitor_thread is not None and self.monitor_thread is not threading.current_thread():
            self.monitor_thread.join(timeout=40)
        with self.operation_lock:
            self.closing = True
            if self.state["phase"] == "recording":
                self._finish("interrupted")
            elif self.record_proc is not None:
                self._fail_session("service shutdown interrupted the recording")
            self._stop_task_pub()
            if self.session_lease is not None:
                self.session_lease.release()
                self.session_lease = None
        if self.return_worker is not None:
            self.return_worker.stop()
        if self.camera_downsampler is not None:
            self.camera_downsampler.stop()

APP: RecorderApp | None = None


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(APP.static_dir), **kwargs)

    def log_message(self, fmt: str, *log_args: Any) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % log_args))

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 128 * 1024:
            raise RuntimeError("请求过大")
        result = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        if not isinstance(result, dict):
            raise RuntimeError("请求必须为 JSON 对象")
        return result

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/status":
            self._json(200, APP.snapshot())
            return
        if path == "/api/history":
            self._json(200, APP.history())
            return
        if path in {"/", "/index.html"}:
            self.path = "/index.html"
        super().do_GET()

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            content_type = str(self.headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise RuntimeError("写入接口仅接受 application/json")
            origin = self.headers.get("Origin")
            if origin:
                parsed = urlparse(origin)
                if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != str(self.headers.get("Host", "")).lower():
                    raise RuntimeError("拒绝跨站录制操作，请在录制服务本身的页面操作")
            if path == "/api/verify":
                self._json(200, APP.start_verify())
                return
            if path == "/api/selection":
                body = self._read_json()
                self._json(200, APP.apply_selection(body.get("groups"), body.get("duration_seconds", 0)))
                return
            if path == "/api/record/start":
                body = self._read_json()
                # The web workflow always records an operator and a canonical task.
                name = validate_operator_name(body.get("operator_name"))
                plan = canonical_plan(body.get("collection_task"), require_dagger_reason=True)
                self._json(
                    200,
                    APP.start_record(
                        str(body.get("name") or ""),
                        body.get("instruction"),
                        body.get("steps"),
                        body.get("diversity"),
                        operator_name=name,
                        collection_task=plan,
                    ),
                )
                return
            if path == "/api/task-plan":
                body = self._read_json()
                self._json(200, {"plan": generate_plan(body.get("category"), body.get("action"))})
                return
            if path == "/api/record/stop":
                body = self._read_json()
                self._json(200, APP.stop_record(body.get("task_success"), body.get("task_result"),
                                               body.get("result_reason", "")))
                return
            if path == "/api/record/abort":
                self._json(200, APP.abort_record())
                return
            if path == "/api/task":
                body = self._read_json()
                self._json(
                    200,
                    APP.apply_task(body.get("instruction"), body.get("steps"), body.get("diversity")),
                )
                return
            if path == "/api/sample":
                self._json(200, APP.resample_diversity())
                return
            if path == "/api/step":
                self._json(200, APP.advance_step())
                return
            self._json(404, {"error": "unknown endpoint"})
        except Exception as exc:
            payload = APP.snapshot()
            payload["error"] = str(exc) or "请求失败"
            self._json(400, payload)


def main() -> int:
    parser = argparse.ArgumentParser(description="Topic verify + ros2 bag web recorder")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--task", type=Path, default=DEFAULT_TASK)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--robot-id", default=os.environ.get("VLN_ROBOT_ID", DEFAULT_ROBOT_ID))
    parser.add_argument("--storage", choices=("mcap", "sqlite3"), default="mcap")
    parser.add_argument("--all-topics", action="store_true", help="record every discovered ROS topic (-a), including later publishers")
    parser.add_argument("--reserve-gb", type=float, default=20, help="hard disk reserve, decimal GB")
    parser.add_argument("--stop-free-gb", type=float, default=22, help="safe-close free space before reserve; additionally forecast 30 seconds")
    parser.add_argument("--resume-free-gb", type=float, default=25, help="minimum space for manual start/restart")
    parser.add_argument("--max-backlog-gb", type=float, default=50, help="maximum local uncleaned raw data (decimal GB)")
    parser.add_argument("--max-session-gb", type=float, default=0, help="optional per-run cap; 0 disables it")
    parser.add_argument("--disk-only", action="store_true",
                        help="admit recordings using mounted-disk free space only; ignore CPFS/backlog gates")
    parser.add_argument("--pack-tar", action="store_true", help="optional legacy tar; off by default")
    parser.add_argument("--no-return-worker", action="store_true", help="worker managed independently")
    parser.add_argument("--camera-downsample", type=Path, default=DEFAULT_CAMERA_DOWNSAMPLE,
                        help="JSON of camera throttle/compress nodes; recorder republishes cameras at a fixed rate")
    parser.add_argument("--no-camera-downsample", action="store_true",
                        help="do not launch camera throttle/compress nodes (cameras must already publish the recorded topics)")
    parser.add_argument("--pipeline-root", type=Path,
                        default=Path(os.environ.get("VLN_PIPELINE_ROOT", str(ROOT.parent))))
    args = parser.parse_args()
    if not args.config.is_file():
        sys.stderr.write(f"config not found: {args.config}\n")
        return 1
    global APP
    APP = RecorderApp(args.config, args.output, DEFAULT_STATIC, args.task,
                      args.robot_id, args.storage, args.pack_tar,
                      DiskPolicy(int(args.reserve_gb * GB), int(args.stop_free_gb * GB), int(args.resume_free_gb * GB),
                                 int(args.max_backlog_gb * GB), int(args.max_session_gb * GB), disk_only=args.disk_only), args.all_topics)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    if not args.no_camera_downsample and args.camera_downsample.is_file():
        try:
            config = json.loads(args.camera_downsample.read_text(encoding="utf-8"))
            commands = camera_commands_for_topics(config, parse_topics(args.config.read_text(encoding="utf-8")))
        except Exception as exc:
            sys.stderr.write(f"camera downsample config invalid, cameras will not be throttled: {exc}\n")
            commands = []
        if commands:
            APP.camera_downsampler = CameraDownsampler(args.pipeline_root, commands, APP.env)
            APP.camera_downsampler.start()
    if not args.no_return_worker:
        APP.return_worker = ReturnWorker(args.pipeline_root, args.output, APP.env)
        try:
            APP.return_worker.start()
        except Exception as exc:
            server.server_close()
            APP.shutdown()
            sys.stderr.write(f"return worker startup failed: {exc}\n")
            return 1
    APP.start_monitor()

    def stop_signal(_signum: int, _frame: Any) -> None:
        # shutdown must run outside the serve_forever thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop_signal)
    signal.signal(signal.SIGINT, stop_signal)
    print(f"recorder web: http://{args.host}:{args.port}", flush=True)
    print(f"config: {args.config}", flush=True)
    print(f"task: {args.task}", flush=True)
    print(f"output: {args.output}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        APP.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
