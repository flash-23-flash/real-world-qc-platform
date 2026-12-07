#!/usr/bin/env python3
"""InternNav real-robot task and visualization dashboard."""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import signal
import subprocess
import tarfile
import threading
import time
import uuid
from pathlib import Path

import uvicorn
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from PIL import Image
from pydantic import BaseModel

from static_grid_planner import plan_reference_path as plan_static_reference_path

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.yaml"
app = FastAPI(title="InternNav real-robot dashboard")
lock = threading.Lock()
planning_lock = threading.Lock()
map_package_lock = threading.Lock()
teleop_lock = threading.Lock()
audit_lock = threading.Lock()
client_process: subprocess.Popen | None = None
client_log = None
client_mode: str | None = None
latest_plan: dict | None = None
teleop_process: subprocess.Popen | None = None
teleop_log = None
teleop_last_command_at = 0.0
teleop_motion_active = False
teleop_last_audit_command: tuple[float, float, bool] | None = None


def manual_override_path() -> Path:
    return state_dir() / "keyboard_override.json"


def set_manual_override(active: bool) -> None:
    """Atomically switch trajectory ownership between the model and keyboard."""
    path = manual_override_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not active:
        path.unlink(missing_ok=True)
        return
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps({"active": True, "updated_at": time.time()}),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def audit_event(event: str, **payload) -> None:
    """Persist low-rate operator/control ownership events as JSON Lines."""
    try:
        log_dir = Path(config()["logging"]["directory"])
        log_dir.mkdir(parents=True, exist_ok=True)
        row = {
            "timestamp": time.time(),
            "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": event,
            **payload,
        }
        path = log_dir / time.strftime("dashboard_audit_%Y%m%d.jsonl", time.gmtime())
        with audit_lock, path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except OSError as exc:
        print(f"dashboard audit log failed: {exc}", flush=True)


def audit_teleop_command(
    linear: float, angular: float, moving: bool, bridge_pid: int | None
) -> None:
    """Record command transitions rather than every browser heartbeat."""
    global teleop_last_audit_command
    command = (round(float(linear), 4), round(float(angular), 4), bool(moving))
    if command == teleop_last_audit_command:
        return
    teleop_last_audit_command = command
    audit_event(
        "teleop_command",
        linear=command[0], angular=command[1], moving=command[2],
        bridge_pid=bridge_pid,
    )


def config() -> dict:
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8"))


def state_dir() -> Path:
    return Path(config()["debug"]["state_directory"])


class StartRequest(BaseModel):
    reference_path: list[list[float]]
    presampled: bool = False
    trajectory_scale: float | None = None
    trajectory_tracker: str | None = None
    task_type: str = "pointnav"
    goal_category: str | None = None
    service_url: str | None = None


def task_context(reference_path: list[list[float]], task_type: str = "pointnav",
                 goal_category: str | None = None) -> dict:
    plan = latest_plan if isinstance(latest_plan, dict) else {}
    map_id = str(plan.get("map_id") or config().get("localization", {}).get("map_name") or "")
    meta = map_catalog().get(map_id)
    map_context = None
    if meta is not None:
        map_context = {
            "map_id": map_id,
            "resolution": meta["resolution"],
            "origin": meta["origin"],
            "width": meta["width"],
            "height": meta["height"],
            "image_png_base64": base64.b64encode(meta["image"].read_bytes()).decode("ascii"),
        }
    raw_path = [] if task_type == "objectnav" else (
        (plan.get("raw_path") or {}).get("points") or reference_path
    )
    return {
        "raw_path": raw_path,
        "selected_goal": (
            None if task_type == "objectnav"
            else plan.get("selected_goal") or reference_path[-1]
        ),
        "map_context": None if task_type == "objectnav" else map_context,
        "task_type": task_type,
        "goal_category": goal_category,
    }


def sanitize_trajectory_scale(value: float | None) -> float:
    if value is None:
        return float(config().get("execution", {}).get("trajectory_scale", 1.0))
    scale = float(value)
    if not math.isfinite(scale):
        raise HTTPException(400, "trajectory_scale must be a finite number")
    return scale


def sanitize_trajectory_tracker(value: str | None) -> str:
    tracker = str(
        value or config().get("execution", {}).get("trajectory_tracker", "vendor")
    ).strip().lower()
    if tracker not in ("vendor", "mpc"):
        raise HTTPException(400, "trajectory_tracker must be vendor or mpc")
    return tracker


class PlanRequest(BaseModel):
    map_id: str
    goal: list[float]
    backend: str | None = None
    frame_id: str = "map"
    start: list[float] | None = None
    goal_yaw: float = 0.0
    sampling_mode: str | None = None
    fixed_count: int | None = None
    spacing_m: float | None = None


class TeleopRequest(BaseModel):
    linear: float = 0.0
    angular: float = 0.0
    active: bool = True


class TrajectoryScaleRequest(BaseModel):
    trajectory_scale: float


def map_catalog() -> dict[str, dict]:
    result = {}
    for root_value in config()["debug"].get("map_roots", []):
        root = Path(root_value)
        if not root.exists():
            continue
        for yaml_path in root.glob("*/2d_map/map_2d.yaml"):
            data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            image_path = Path(data["image"])
            if not image_path.is_absolute():
                image_path = yaml_path.parent / image_path
            with Image.open(image_path) as map_image_file:
                image_width, image_height = map_image_file.size
            map_id = yaml_path.parents[1].name
            result[map_id] = {"id": map_id, "yaml": yaml_path, "image": image_path,
                              "resolution": float(data["resolution"]),
                              "origin": [float(v) for v in data["origin"]],
                              "width": int(data.get("width", image_width)),
                              "height": int(data.get("height", image_height))}
    return result


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML


def launch_client(
    mode: str, reference_path: list[list[float]] | None = None, presampled: bool = False,
    context: dict | None = None,
) -> dict:
    global client_process, client_log, client_mode
    log_dir = Path(config()["logging"]["directory"])
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / time.strftime(f"dashboard_{mode}_%Y%m%d_%H%M%S.log")
    client_log = log_path.open("ab", buffering=0)
    (state_dir() / "ros_client_ready.json").unlink(missing_ok=True)
    command = [str(ROOT / "run_client.sh"), "--mode", mode]
    if reference_path is not None:
        command += ["--reference-path-json", json.dumps(reference_path)]
        if presampled:
            command += ["--reference-path-presampled"]
        if context is not None:
            context_path = state_dir() / "initial_task_context.json"
            context_path.write_text(json.dumps(context), encoding="utf-8")
            command += ["--task-context-file", str(context_path)]
    client_process = subprocess.Popen(
        command, cwd=ROOT, stdout=client_log, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    client_mode = mode
    audit_event(
        "client_started", mode=mode, pid=client_process.pid,
        child_log=str(log_path), reference_points=len(reference_path or []),
    )
    return {"pid": client_process.pid, "log": str(log_path), "mode": mode}


def launch_teleop_bridge() -> dict:
    global teleop_process, teleop_log
    if teleop_process is not None and teleop_process.poll() is None:
        return {"pid": teleop_process.pid, "running": True}
    log_dir = Path(config()["logging"]["directory"])
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / time.strftime("web_teleop_%Y%m%d_%H%M%S.log")
    teleop_log = log_path.open("ab", buffering=0)
    teleop_process = subprocess.Popen(
        [str(ROOT / "run_web_teleop_bridge.sh")], cwd=ROOT,
        stdin=subprocess.PIPE, stdout=teleop_log, stderr=subprocess.STDOUT,
        text=True, bufsize=1, start_new_session=True,
    )
    audit_event(
        "teleop_bridge_started", pid=teleop_process.pid, child_log=str(log_path)
    )
    return {"pid": teleop_process.pid, "running": True, "log": str(log_path)}


def write_teleop(linear: float, angular: float, active: bool = True) -> dict:
    global teleop_last_command_at, teleop_motion_active
    if abs(linear) > 0.5 or abs(angular) > 0.5:
        raise HTTPException(400, "web teleop is limited to 0.50 m/s and 0.50 rad/s")
    moving = bool(active and (abs(linear) > 1e-6 or abs(angular) > 1e-6))
    with teleop_lock:
        # Send one stop command on a motion-to-idle transition, then ignore
        # idle heartbeats so another controller can own /chassis/cmd_vel.
        bridge_running = teleop_process is not None and teleop_process.poll() is None
        if not moving and not teleop_motion_active:
            teleop_last_command_at = time.time()
            audit_teleop_command(
                0.0, 0.0, False,
                teleop_process.pid if bridge_running else None,
            )
            return {"ok": True, "linear": 0.0, "angular": 0.0,
                    "active": False,
                    "bridge_pid": teleop_process.pid if bridge_running else None}
        if not moving and not bridge_running:
            teleop_motion_active = False
            teleop_last_command_at = time.time()
            audit_teleop_command(0.0, 0.0, False, None)
            return {"ok": True, "linear": 0.0, "angular": 0.0,
                    "active": False, "bridge_pid": None}
        launch_teleop_bridge()
        assert teleop_process is not None
        if teleop_process.stdin is None or teleop_process.poll() is not None:
            raise HTTPException(503, "web teleop ROS bridge is unavailable")
        try:
            teleop_process.stdin.write(json.dumps({
                "linear": float(linear), "angular": float(angular),
                "active": moving,
            }, separators=(",", ":")) + "\n")
            teleop_process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            teleop_motion_active = False
            raise HTTPException(503, f"web teleop ROS bridge failed: {exc}") from exc
        teleop_motion_active = moving
        teleop_last_command_at = time.time()
        audit_teleop_command(
            float(linear), float(angular), moving, teleop_process.pid
        )
        return {"ok": True, "linear": float(linear), "angular": float(angular),
                "active": moving,
                "bridge_pid": teleop_process.pid}


@app.on_event("startup")
def start_background_helpers() -> None:
    """Start sensor observation; the ROS teleop bridge is launched lazily."""
    global client_process
    # A dashboard restart must not inherit keyboard ownership from an old run.
    set_manual_override(False)
    with lock:
        if client_process is None or client_process.poll() is not None:
            launch_client("observe")


@app.on_event("shutdown")
def stop_background_helpers() -> None:
    global teleop_process, teleop_log
    with teleop_lock:
        if teleop_process is not None and teleop_process.poll() is None:
            if teleop_process.stdin is not None:
                try:
                    teleop_process.stdin.write(
                        '{"linear":0.0,"angular":0.0,"active":false}\n'
                    )
                    teleop_process.stdin.flush()
                    teleop_process.stdin.close()
                except (BrokenPipeError, OSError):
                    pass
            try:
                teleop_process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                os.killpg(teleop_process.pid, signal.SIGTERM)
        teleop_process = None
        if teleop_log is not None:
            teleop_log.close()
            teleop_log = None
    set_manual_override(False)
    # Do not leave an untracked model client publishing trajectories after the
    # dashboard itself exits or is restarted.
    with lock:
        stop_inference()


@app.get("/api/status")
def status():
    with lock:
        running = client_process is not None and client_process.poll() is None
        pid = client_process.pid if running else None
    overridden = manual_override_path().exists()
    return {"running": running, "pid": pid, "mode": client_mode,
            "execution_enabled": running and client_mode == "navigate" and not overridden,
            "manual_override_active": overridden}


@app.get("/api/teleop/status")
def teleop_status():
    with teleop_lock:
        running = teleop_process is not None and teleop_process.poll() is None
        pid = teleop_process.pid if running else None
    return {"running": running, "pid": pid, "topic": "/chassis/cmd_vel",
            "model_execution_suppressed": manual_override_path().exists(),
            "max_linear": 0.5, "max_angular": 0.5,
            "watchdog_s": 0.2, "last_command_at": teleop_last_command_at}


@app.post("/api/teleop")
def teleop(request: TeleopRequest):
    # Keyboard takeover keeps model inference and visualization alive while the
    # robot client suppresses trajectory publication. Releasing it lets the next
    # fresh model response resume trajectory execution.
    was_active = manual_override_path().exists()
    set_manual_override(bool(request.active))
    if was_active != bool(request.active):
        audit_event(
            "keyboard_takeover_started" if request.active else "keyboard_takeover_released",
            owner="keyboard" if request.active else "model",
            model_mode=client_mode,
            model_pid=(client_process.pid if client_process is not None else None),
        )
    linear = float(request.linear) if request.active else 0.0
    angular = float(request.angular) if request.active else 0.0
    result = write_teleop(linear, angular, request.active)
    result["model_execution_suppressed"] = bool(request.active)
    return result


@app.post("/api/trajectory_scale")
def set_trajectory_scale(request: TrajectoryScaleRequest):
    scale = sanitize_trajectory_scale(request.trajectory_scale)
    path = state_dir() / "trajectory_scale.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps({
        "trajectory_scale": scale,
        "updated_at": time.time(),
    }), encoding="utf-8")
    os.replace(temporary, path)
    audit_event("trajectory_scale_updated", trajectory_scale=scale)
    return {"ok": True, "trajectory_scale": scale}


def monitor_snapshot() -> dict:
    """Small viewer-compatible snapshot backed by this robot client."""
    state = latest_state()
    pose = state.get("pose") if isinstance(state, dict) else None
    tracked_pose = None
    if state.get("pose_frame") == "map" and isinstance(pose, dict):
        position = pose.get("position")
        rotation = pose.get("rotation")
        if isinstance(position, list) and len(position) >= 2 and isinstance(rotation, list):
            x, y, z, w = [float(value) for value in rotation]
            yaw = math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z))
            tracked_pose = [float(position[0]), float(position[1]), yaw]
    updated_at = float(state.get("updated_at") or 0.0)
    map_name = str(config().get("localization", {}).get("map_name") or "")
    return {
        "server_time": time.time(),
        "brain": {"vln_state": state.get("task_status"), "executor_mode": client_mode},
        "daemon": {
            "reachable": True,
            "url": "internnav-client-v2",
            "tracked_pose": tracked_pose,
            "tracked_pose_stale": tracked_pose is None or time.time() - updated_at > 2.0,
            "tracked_pose_age_sec": max(0.0, time.time() - updated_at) if updated_at else None,
            "map_list": sorted(map_catalog()),
            "health": {
                "ros_ok": True,
                "modules_ready": tracked_pose is not None,
                "localization_map": map_name,
            },
        },
        "camera": {
            "rgb_url": "/api/image/chassis_rgb",
            "rgb_updated_at": updated_at,
            "capture_at": (state.get("sensor_stamps") or {}).get("chassis_rgb"),
            "width": 640,
            "height": 480,
        },
        "timing": {
            **(state.get("timing") or {}),
            "planning": ((state.get("planned_path") or latest_plan or {}).get("timing") or {}),
        },
    }


@app.get("/healthz")
def monitor_health():
    return {"ok": True, "service": "internnav-client-v2"}


@app.get("/monitor/snapshot")
def get_monitor_snapshot():
    return monitor_snapshot()


@app.get("/monitor/maps")
def get_monitor_maps():
    return {"ok": True, "map_list": sorted(map_catalog())}


@app.get("/monitor/current_map")
def get_monitor_current_map():
    name = str(config().get("localization", {}).get("map_name") or "")
    meta = map_catalog().get(name)
    if meta is None:
        raise HTTPException(404, f"map package not found: {name}")
    root = meta["yaml"].parents[2]
    files = [path for path in root.rglob("*") if path.is_file()]
    return {
        "ok": True,
        "current_map": name,
        "available": True,
        "mtime": root.stat().st_mtime,
        "size_bytes": sum(path.stat().st_size for path in files),
    }


@app.get("/monitor/map_package/{map_name}")
def get_monitor_map_package(map_name: str):
    meta = map_catalog().get(map_name)
    if meta is None:
        raise HTTPException(404, "unknown map")
    root = meta["yaml"].parents[2]
    output = state_dir() / f"map_package_{map_name}.tar"
    with map_package_lock:
        if not output.exists() or output.stat().st_mtime < root.stat().st_mtime:
            temporary = output.with_suffix(".tar.tmp")
            with tarfile.open(temporary, "w") as archive:
                archive.add(root, arcname=map_name)
            os.replace(temporary, output)
    return FileResponse(
        output, media_type="application/x-tar", filename=f"{map_name}.tar",
        headers={"Cache-Control": "no-store", "X-Map-Name": map_name},
    )


@app.get("/monitor/record/robot_info")
def get_monitor_robot_info():
    return {"ok": True, "robot_id": "ex001", "robot_typr": "ex001"}


@app.get("/api/maps")
def maps():
    selected = str(config().get("localization", {}).get("map_name") or "")
    return [
        {
            **{k: v for k, v in item.items() if k not in ("yaml", "image")},
            "localization_map": item["id"] == selected,
        }
        for item in map_catalog().values()
    ]


@app.get("/api/maps/{map_id}/image")
def map_image(map_id: str):
    meta = map_catalog().get(map_id)
    if meta is None:
        raise HTTPException(404, "unknown map")
    output = state_dir() / f"map_{map_id}.png"
    if not output.exists() or output.stat().st_mtime < meta["image"].stat().st_mtime:
        Image.open(meta["image"]).convert("L").save(output)
    return FileResponse(output, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/api/plan")
def plan(request: PlanRequest):
    """Ask Nav2 to compute a path; this endpoint never starts navigation."""
    global latest_plan
    meta = map_catalog().get(request.map_id)
    if meta is None:
        raise HTTPException(404, "unknown map")
    if len(request.goal) < 2:
        raise HTTPException(400, "goal requires x,y")
    if request.frame_id != "map":
        raise HTTPException(409, "Nav2 global planning requires a map-frame goal")
    localization_map = str(config().get("localization", {}).get("map_name") or "")
    if request.map_id != localization_map:
        raise HTTPException(
            409,
            f"selected map {request.map_id} is not the localization map "
            f"{localization_map}; switch localization explicitly before planning",
        )
    settings = config()["planning"]
    sampling = config()["reference_path"]
    sampling_mode = request.sampling_mode or str(
        sampling.get("sampling_mode", "fixed_count")
    )
    if sampling_mode not in ("fixed_count", "spacing"):
        raise HTTPException(400, "sampling_mode must be fixed_count or spacing")
    fixed_count = (
        int(request.fixed_count) if request.fixed_count is not None
        else int(sampling.get("fixed_count", 5))
    )
    spacing_m = (
        float(request.spacing_m) if request.spacing_m is not None
        else float(sampling.get("spacing_m", 3.0))
    )
    if fixed_count < 1:
        raise HTTPException(400, "fixed_count must be at least 1")
    if spacing_m <= 0:
        raise HTTPException(400, "spacing_m must be positive")
    backend = str(request.backend or settings.get("backend", "static_grid"))
    if backend not in ("direct_goal", "static_grid", "nav2"):
        raise HTTPException(400, "backend must be direct_goal, static_grid or nav2")

    def goal_fallback(error: str, elapsed_s: float) -> dict:
        """Always provide the model with the selected map goal when planning fails."""
        goal = [
            float(request.goal[0]),
            float(request.goal[1]),
            float(request.goal[2]) if len(request.goal) >= 3 else 0.0,
        ]
        return {
            "ok": True,
            "execution_started": False,
            "backend": backend,
            "fallback": True,
            "fallback_reason": "planning_failed_single_goal",
            "planning_error": error,
            "raw_path": {
                "frame_id": "map",
                "source_frame_id": "map",
                "points": [goal],
                "count": 1,
                "goal": goal,
            },
            "reference_path": [goal],
            "selected_goal": goal,
            "sampling": {
                "mode": "single_goal_fallback",
                "fixed_count": fixed_count,
                "spacing_m": spacing_m,
            },
            "map_id": request.map_id,
            "planned_at": time.time(),
            "timing": {"api_total_s": elapsed_s},
        }

    if backend == "direct_goal":
        goal = [float(request.goal[0]), float(request.goal[1]),
                float(request.goal[2]) if len(request.goal) >= 3 else 0.0]
        result = {
            "ok": True, "execution_started": False, "backend": backend,
            "fallback": False,
            "raw_path": {"frame_id": "map", "source_frame_id": "map",
                         "points": [goal], "count": 1, "goal": goal},
            "reference_path": [goal], "selected_goal": goal,
            "sampling": {"mode": "direct_goal", "fixed_count": 1,
                         "spacing_m": spacing_m},
            "map_id": request.map_id, "planned_at": time.time(),
            "timing": {"api_total_s": 0.0},
        }
        latest_plan = result
        return result

    if backend == "static_grid":
        start = request.start
        if start is None:
            state = latest_state()
            pose = state.get("pose") if isinstance(state, dict) else None
            start = pose.get("position") if isinstance(pose, dict) else None
        if not isinstance(start, list) or len(start) < 2:
            raise HTTPException(409, "static-grid planning requires a current map-frame start pose")
        with planning_lock:
            api_planning_started = time.monotonic()
            try:
                result = plan_static_reference_path(
                    yaml_path=meta["yaml"],
                    start=start,
                    goal=request.goal,
                    sampling_mode=sampling_mode,
                    fixed_count=fixed_count,
                    spacing_m=spacing_m,
                    inflation_radius_m=float(settings.get("static_inflation_radius_m", 0.0)),
                    snap_radius_m=float(settings.get("static_snap_radius_m", 1.0)),
                    allow_unknown=bool(settings.get("static_allow_unknown", False)),
                    max_expansions=int(settings.get("static_max_expansions", 2_000_000)),
                )
            except (OSError, ValueError, RuntimeError) as exc:
                api_planning_s = time.monotonic() - api_planning_started
                result = goal_fallback(f"static-grid planning failed: {exc}", api_planning_s)
                latest_plan = result
                return result
            api_planning_s = time.monotonic() - api_planning_started
        result["map_id"] = request.map_id
        result["planned_at"] = time.time()
        result.setdefault("timing", {})["api_total_s"] = api_planning_s
        latest_plan = result
        return result
    command = [
        str(ROOT / "run_plan_only.sh"),
        "--goal-x", str(float(request.goal[0])),
        "--goal-y", str(float(request.goal[1])),
        "--goal-yaw", str(float(request.goal_yaw)),
        "--planner-id", str(settings.get("planner_id", "ThetaStar")),
        "--action-name", str(settings.get("action_name", "/compute_path_to_pose")),
        "--tracked-pose-topic", str(settings.get("tracked_pose_topic", "/tracked_pose")),
        "--odom-topic", str(config().get("topics", {}).get("odom", "/odom")),
        "--timeout-s", str(float(settings.get("timeout_s", 15.0))),
        "--pose-sync-tolerance-s", str(float(settings.get("pose_sync_tolerance_s", 0.25))),
        "--endpoint-tolerance-m", str(float(settings.get("endpoint_tolerance_m", 0.75))),
        "--sampling-mode", sampling_mode,
        "--fixed-count", str(fixed_count),
        "--spacing-m", str(spacing_m),
    ]
    timeout = float(settings.get("timeout_s", 15.0)) + 10.0
    with planning_lock:
        api_planning_started = time.monotonic()
        try:
            completed = subprocess.run(
                command, cwd=ROOT, capture_output=True, text=True,
                timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            api_planning_s = time.monotonic() - api_planning_started
            result = goal_fallback(
                f"Nav2 planning helper timed out after {timeout:.1f}s", api_planning_s
            )
            latest_plan = result
            return result
        api_planning_s = time.monotonic() - api_planning_started
    marker = "PLAN_RESULT_JSON="
    result = None
    for line in reversed(completed.stdout.splitlines()):
        if line.startswith(marker):
            try:
                result = json.loads(line[len(marker):])
            except json.JSONDecodeError:
                pass
            break
    if not isinstance(result, dict):
        detail = (completed.stderr or completed.stdout or "planner returned no result").strip()
        result = goal_fallback(detail[-1000:], api_planning_s)
        latest_plan = result
        return result
    if not result.get("ok"):
        result = goal_fallback(
            str(result.get("error") or "Nav2 planning failed"), api_planning_s
        )
        latest_plan = result
        return result
    result["backend"] = backend
    result["map_id"] = request.map_id
    result["selected_goal"] = [float(request.goal[0]), float(request.goal[1]), 0.0]
    result["planned_at"] = time.time()
    result.setdefault("timing", {})["api_total_s"] = api_planning_s
    latest_plan = result
    return result


@app.get("/api/plan/latest")
def get_latest_plan():
    return latest_plan or {"ok": False, "waiting": True, "execution_started": False}


@app.get("/api/state")
def latest_state():
    path = state_dir() / "latest_state.json"
    if not path.exists():
        return {"waiting": True, "execution_enabled": True}
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        if latest_plan is not None:
            result["planned_path"] = latest_plan
        result["served_at"] = time.time()
        return result
    except (OSError, json.JSONDecodeError):
        return {"waiting": True, "reason": "state is being updated"}


@app.get("/api/image/{name}")
def image(name: str):
    allowed = {"head_rgb", "head_depth", "chassis_rgb", "chassis_depth"}
    if name not in allowed:
        raise HTTPException(404, "unknown image")
    path = state_dir() / f"{name}.jpg"
    if not path.exists():
        raise HTTPException(404, "image not ready")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/runtime_config")
def runtime_config():
    return {"service_url": str(config().get("service_url") or "")}


@app.post("/api/start")
def start(request: StartRequest):
    global client_process
    task_type = str(request.task_type or "pointnav").strip().lower()
    if task_type not in ("pointnav", "objectnav"):
        raise HTTPException(400, "task_type must be pointnav or objectnav")
    if task_type == "pointnav" and (
        not request.reference_path or any(len(point) != 3 for point in request.reference_path)
    ):
        raise HTTPException(400, "pointnav reference_path must contain [x,y,z] points")
    if task_type == "objectnav":
        request.reference_path = []
    # Release direct velocity control before the trajectory controller starts.
    write_teleop(0.0, 0.0, False)
    set_manual_override(False)
    trajectory_scale = sanitize_trajectory_scale(request.trajectory_scale)
    trajectory_tracker = sanitize_trajectory_tracker(request.trajectory_tracker)
    goal_category = str(request.goal_category or "").strip() or None
    if task_type == "objectnav" and goal_category is None:
        raise HTTPException(400, "objectnav requires goal_category")
    context = task_context(request.reference_path, task_type, goal_category)
    service_url = str(request.service_url or config().get("service_url") or "").strip().rstrip("/")
    if not service_url.startswith(("http://", "https://")) or any(
        char.isspace() for char in service_url
    ):
        raise HTTPException(400, "service_url must be a valid HTTP(S) URL")
    context["service_url"] = service_url
    context["trajectory_scale"] = trajectory_scale
    context["trajectory_tracker"] = trajectory_tracker
    with lock:
        if client_process is not None and client_process.poll() is None:
            if client_mode == "navigate":
                state = latest_state()
                status = str(state.get("task_status", "")) if isinstance(state, dict) else ""
                if status in ("RUNNING", "STARTING"):
                    raise HTTPException(409, "navigation task is already running")
                command_path = state_dir() / "next_navigation_task.json"
                temp_path = state_dir() / ".next_navigation_task.json.tmp"
                temp_path.write_text(json.dumps({
                    "task_id": str(uuid.uuid4()),
                    "reference_path": request.reference_path,
                    "presampled": request.presampled,
                    "trajectory_scale": trajectory_scale,
                    "trajectory_tracker": trajectory_tracker,
                    **context,
                }), encoding="utf-8")
                os.replace(temp_path, command_path)
                return {
                    "started": True, "pid": client_process.pid,
                    "mode": "navigate", "reused_client": True,
                    "execution_enabled": True,
                }
            stop_inference()
        (state_dir() / "next_navigation_task.json").unlink(missing_ok=True)
        result = launch_client("navigate", request.reference_path, request.presampled, context)
        return {"started": True, **result, "execution_enabled": True}


def stop_inference() -> int | None:
    global client_process, client_log, client_mode
    set_manual_override(False)
    stopped_pid = client_process.pid if client_process is not None else None
    stopped_mode = client_mode
    stop_started = time.monotonic()
    stop_method = "none"
    stop_service_latency_s = None
    if client_process is not None and client_process.poll() is None:
        if client_mode == "navigate":
            token = str(uuid.uuid4())
            request_path = state_dir() / "stop_navigation_request.json"
            ack_path = state_dir() / "stop_navigation_ack.json"
            acknowledgement = None
            ready = False
            try:
                ready_state = json.loads(
                    (state_dir() / "ros_client_ready.json").read_text(encoding="utf-8")
                )
                ready = (
                    int(ready_state.get("pid", -1)) == client_process.pid
                    and ready_state.get("mode") == "navigate"
                )
            except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
                pass
            if ready:
                ack_path.unlink(missing_ok=True)
                temporary = request_path.with_name(f".{request_path.name}.tmp")
                temporary.write_text(json.dumps({
                    "token": token,
                    "requested_at": time.time(),
                }), encoding="utf-8")
                os.replace(temporary, request_path)
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and client_process.poll() is None:
                    try:
                        candidate = json.loads(ack_path.read_text(encoding="utf-8"))
                        if candidate.get("token") == token:
                            acknowledgement = candidate
                            break
                    except (FileNotFoundError, OSError, json.JSONDecodeError):
                        pass
                    time.sleep(0.02)
            if acknowledgement is not None and acknowledgement.get("success"):
                stop_method = "persistent_ros_client"
                stop_service_latency_s = acknowledgement.get("service_latency_s")
            else:
                # Preserve the old independent CLI path as a safety fallback when
                # the long-lived client is unhealthy or cannot acknowledge STOP.
                stop_method = "ros2_cli_fallback"
                try:
                    subprocess.run(
                        ["/bin/bash", "-lc",
                         "source /opt/ros/jazzy/setup.bash; "
                         "source /opt/xr/bot/setup.bash; "
                         "ros2 service call /local_nav/stop_navigation_task "
                         "protocol/srv/ServiceTrigger '{}'"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=5, check=False,
                    )
                except subprocess.TimeoutExpired:
                    pass
        os.killpg(client_process.pid, signal.SIGTERM)
        try:
            client_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(client_process.pid, signal.SIGTERM)
            client_process.wait(timeout=5)
    code = client_process.returncode if client_process is not None else None
    client_process = None
    client_mode = None
    for name in (
        "ros_client_ready.json", "stop_navigation_request.json", "stop_navigation_ack.json"
    ):
        (state_dir() / name).unlink(missing_ok=True)
    if client_log is not None:
        client_log.close()
        client_log = None
    if stopped_pid is not None:
        audit_event(
            "client_stopped", pid=stopped_pid, mode=stopped_mode,
            returncode=code,
            stop_method=stop_method,
            stop_service_latency_s=stop_service_latency_s,
            stop_total_s=time.monotonic() - stop_started,
        )
    return code


@app.post("/api/pause")
def pause():
    with lock:
        code = stop_inference()
        observer = launch_client("observe")
    return {"stopped": True, "returncode": code, "observer": observer}


@app.post("/api/stop")
def stop():
    """Stop the client; its SIGINT handler cancels the current navigation task."""
    with lock:
        code = stop_inference()
    return {"stopped": True, "returncode": code,
            "detail": "client stopped and current navigation task cancelled"}


HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>InternNav Dry Run</title>
<style>
body{margin:0;background:#10151d;color:#e8edf5;font:14px system-ui}header{padding:12px 18px;background:#192231;display:flex;gap:10px;align-items:center}.safe{color:#58df91;font-weight:700}.bad{color:#ff6b6b}button{padding:8px 14px;border:0;border-radius:5px;cursor:pointer}#start{background:#3978e8;color:white}#stop{background:#dc4c4c;color:white}.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;padding:10px}.card{background:#192231;border-radius:7px;padding:10px}.cams{display:grid;grid-template-columns:1fr 1fr;gap:6px}.cams img{width:100%;min-height:160px;object-fit:contain;background:#080b10}textarea{width:100%;height:62px;background:#0d121a;color:#dfe8f5;border:1px solid #39475b}canvas{width:100%;height:470px;background:#0b1017}pre{white-space:pre-wrap;max-height:210px;overflow:auto}.tabs button{background:#344258;color:white;margin-right:5px}.hidden{display:none}@media(max-width:900px){.grid{grid-template-columns:1fr}}
</style></head><body>
<header><b>InternNav 真机 Dry-run</b><span id="safety" class="safe">执行硬断开：机器人不会运动</span><span id="proc"></span></header>
<div class="grid"><section class="card"><b>任务控制</b><p>世界坐标 A* 路径，每点 [x,y,z]；默认固定采样 5 点。</p>
<textarea id="path">[[0,0,0],[3,0,0]]</textarea><p><button id="start" onclick="startRun()">一键启动推理</button> <button id="stop" onclick="stopRun()">停止推理（不发送机器人命令）</button></p><div id="message"></div>
<div class="tabs"><button onclick="view('first')">第一视角</button><button onclick="view('bev')">上帝视角</button></div>
<div id="first" class="cams"><div>Head RGB<img id="head_rgb"></div><div>Head Depth<img id="head_depth"></div><div>Chassis RGB<img id="chassis_rgb"></div><div>Chassis Depth<img id="chassis_depth"></div></div>
<div id="bev" class="hidden"><p>可选 BEV 地图：<input type="file" accept="image/*" onchange="loadMap(event)"></p><canvas id="map" width="800" height="600"></canvas><small>蓝色实线=A*参考轨迹；绿色实线=机器人历史轨迹；黄色虚线=模型未来轨迹。无地图时自动按轨迹范围缩放。</small></div></section>
<section class="card"><b>模型输出（仅展示/落盘）</b><pre id="meta">等待数据...</pre><b>Chassis 轨迹与 pixel goal</b><div style="position:relative"><img id="overlay" style="width:100%;background:#080b10"><canvas id="overlayCanvas" width="800" height="450" style="position:absolute;inset:0;height:100%"></canvas></div></section></div>
<script>
let state={},mapImage=null; const q=x=>document.getElementById(x);
function view(name){q('first').classList.toggle('hidden',name!='first');q('bev').classList.toggle('hidden',name!='bev');drawMap()}
async function call(url,opt={}){let r=await fetch(url,opt);let j=await r.json();if(!r.ok)throw Error(j.detail||r.statusText);return j}
async function startRun(){try{let p=JSON.parse(q('path').value);let j=await call('/api/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({reference_path:p})});q('message').textContent='已启动 PID '+j.pid+'；执行仍为关闭';}catch(e){q('message').textContent=e}}
async function stopRun(){try{let j=await call('/api/stop',{method:'POST'});q('message').textContent='推理已停止；未发送机器人控制命令';}catch(e){q('message').textContent=e}}
function loadMap(e){let f=e.target.files[0];if(!f)return;mapImage=new Image();mapImage.onload=drawMap;mapImage.src=URL.createObjectURL(f)}
function pts(a){return (a||[]).filter(p=>Array.isArray(p)&&p.length>=2&&isFinite(p[0])&&isFinite(p[1]))}
function drawMap(){let c=q('map'),x=c.getContext('2d');x.clearRect(0,0,c.width,c.height);if(mapImage)x.drawImage(mapImage,0,0,c.width,c.height);let ref=pts(state.reference_path),hist=pts(state.pose_history),local=pts(state.parsed_command&&state.parsed_command.trajectory);let pose=state.pose&&state.pose.position,rot=state.pose&&state.pose.rotation;let future=[];if(pose&&rot&&local.length){let yaw=Math.atan2(2*(rot[3]*rot[2]+rot[0]*rot[1]),1-2*(rot[1]*rot[1]+rot[2]*rot[2])),co=Math.cos(yaw),si=Math.sin(yaw);future=local.map(p=>[pose[0]+co*p[0]-si*p[1],pose[1]+si*p[0]+co*p[1]])}let all=[...ref,...hist,...future];if(!all.length)return;let xs=all.map(p=>p[0]),ys=all.map(p=>p[1]),pad=1,minx=Math.min(...xs)-pad,maxx=Math.max(...xs)+pad,miny=Math.min(...ys)-pad,maxy=Math.max(...ys)+pad;let cv=p=>[30+(p[0]-minx)/(maxx-minx||1)*(c.width-60),c.height-30-(p[1]-miny)/(maxy-miny||1)*(c.height-60)];function line(a,color,dash=[]){if(!a.length)return;x.strokeStyle=color;x.lineWidth=3;x.setLineDash(dash);x.beginPath();a.forEach((p,i)=>{let z=cv(p);i?x.lineTo(...z):x.moveTo(...z)});x.stroke();x.setLineDash([])}line(ref,'#4a8cff');line(hist,'#45df8a');line(future,'#ffd84a',[10,8]);if(pose){let p=cv(pose);x.fillStyle='#ff5c5c';x.beginPath();x.arc(...p,7,0,7);x.fill()}}
function drawOverlay(){let c=q('overlayCanvas'),x=c.getContext('2d'),cmd=state.parsed_command||{};x.clearRect(0,0,c.width,c.height);let pg=cmd.pixel_goal;if(pg&&pg.length>=2){x.strokeStyle='#ff3030';x.lineWidth=4;x.beginPath();x.arc(pg[0],pg[1],14,0,7);x.stroke();x.beginPath();x.moveTo(pg[0]-20,pg[1]);x.lineTo(pg[0]+20,pg[1]);x.moveTo(pg[0],pg[1]-20);x.lineTo(pg[0],pg[1]+20);x.stroke()}}
async function poll(){try{let st=await call('/api/status');state=await call('/api/state');q('proc').textContent=st.running?'推理运行 PID '+st.pid:'推理未运行';q('safety').className=st.execution_enabled?'bad':'safe';q('meta').textContent=JSON.stringify(state,null,2);let t=Date.now();for(let n of ['head_rgb','head_depth','chassis_rgb','chassis_depth'])q(n).src='/api/image/'+n+'?t='+t;q('overlay').src='/api/image/chassis_rgb?t='+t;drawMap();drawOverlay()}catch(e){q('message').textContent=e}setTimeout(poll,1000)}poll();
</script></body></html>"""

# Primary operator layout. Chassis RGB and the map are always visible; head/depth
# views are opt-in so they do not consume the default debugging workspace.
HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>InternNav Robot Debug</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#0d1219;color:#e8edf5;font:14px system-ui}header{padding:12px 18px;background:#192332;display:flex;gap:14px;align-items:center;position:sticky;top:0;z-index:3}.safe{color:#54df8d;font-weight:700}.danger{color:#ff6969;font-weight:700}.toolbar{padding:10px 14px;background:#141d29;display:grid;grid-template-columns:2fr 1fr;gap:12px}.panel{background:#192332;border-radius:7px;padding:10px}.main{display:grid;grid-template-columns:1fr 1fr;gap:10px;padding:10px}.cameraBox{position:relative;background:#070a0e;min-height:360px}.cameraBox img{width:100%;display:block}.cameraBox canvas{position:absolute;inset:0;width:100%;height:100%}#map,#ego{width:100%;max-height:650px;object-fit:contain;background:#080c12}#map{cursor:crosshair;touch-action:none}#map.dragging{cursor:grabbing}#ego{margin-top:8px;max-height:330px;cursor:crosshair}.optional{display:grid;grid-template-columns:1fr 1fr;gap:8px;padding:0 10px 10px}.optional img{width:100%;background:#070a0e}.hidden{display:none}button{padding:8px 13px;border:0;border-radius:5px;color:#fff;cursor:pointer;background:#3d5069}#start{background:#3478e5}#pause{background:#997220}#stop{background:#dc3d3d;font-weight:700}#teleopEnable.active{background:#c87818}.teleopKey{display:inline-block;min-width:25px;padding:3px 6px;margin:1px;text-align:center;border:1px solid #61728a;border-radius:4px;background:#263347;font-weight:700}input,select,textarea{background:#0c121a;color:#e8edf5;border:1px solid #40506a;padding:6px;border-radius:4px}textarea{width:100%;height:54px}small{color:#aab6c8}pre{max-height:180px;overflow:auto;white-space:pre-wrap}.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.legend span{margin-right:12px}.timing{margin:0 10px 10px;overflow:auto}.timing table{width:100%;border-collapse:collapse}.timing th,.timing td{border:1px solid #35445a;padding:6px 8px;text-align:left}.timing th{background:#243247}.timing td:nth-child(2),.timing td:nth-child(3){font-variant-numeric:tabular-nums;white-space:nowrap}@media(max-width:1000px){.main,.toolbar{grid-template-columns:1fr}}
</style></head><body>
<header><b>InternNav 真机导航</b><span id="execution" class="danger">执行模式</span><span id="proc"></span><span id="pose"></span></header>
    <div class="toolbar"><section id="pointNavPanel" class="panel"><b>目标与参考路径（仅 PointNav）</b><div class="row"><label>地图 <select id="mapSelect" onchange="selectMap()"></select></label><label>规划器 <select id="planningBackend"><option value="direct_goal">不规划，目标单点（默认）</option><option value="nav2">Nav2 ThetaStar（实时 costmap）</option><option value="static_grid">静态栅格 A*</option></select></label><button id="planButton" onclick="planClickedGoal()">生成参考路径</button><label>机器人坐标目标 forward <input id="forward" type="number" step="0.1" value="3"></label><label>left <input id="left" type="number" step="0.1" value="0"></label><button onclick="planRobotGoal()">转换并规划</button></div><div class="row"><label>参考轨迹采样 <select id="samplingMode" onchange="updateSamplingUi()"><option value="fixed_count">固定点数</option><option value="spacing">固定距离</option></select></label><label>点数 <input id="fixedCount" type="number" min="1" step="1" value="5"></label><label>间距(m) <input id="spacingM" type="number" min="0.01" step="0.1" value="3.0"></label><label>模型轨迹放大 <input id="trajectoryScale" type="number" step="0.1" value="1"></label><label>轨迹跟踪器 <select id="trajectoryTracker"><option value="vendor">厂商 trajectory_chunk（默认）</option><option value="mpc">MPC 直发底盘速度（实验）</option></select></label></div><small id="goalHelp">默认直接把选定目标作为单点 reference_path；Nav2/静态 A* 只生成参考路径，不直接执行。</small><textarea id="path" placeholder="reference_path 将显示在这里"></textarea></section>
<section class="panel"><b>任务控制</b><div class="row"><label>任务类型 <select id="taskType" onchange="updateTaskUi()"><option value="pointnav">PointNav</option><option value="objectnav">ObjectNav</option></select></label><label id="objectCategoryLabel" class="hidden">物体类别 <input id="objectCategory" list="objectCategories" placeholder="选择或输入类别"><datalist id="objectCategories"><option value="Chair"><option value="Door"><option value="Window"><option value="Wardrobe"><option value="Plant"><option value="Curtain"><option value="Rug"><option value="Lamp"><option value="TV"><option value="Cabinet"><option value="Table"><option value="Sofa"><option value="Bed"><option value="Refrigerator"><option value="Toilet"></datalist></label></div><div class="row"><label>模型服务 <input id="serviceUrl" list="serviceUrls" size="30" placeholder="http://IP:PORT"><datalist id="serviceUrls"><option value="http://PRIVATE_NETWORK_HOST:43818"><option value="http://PRIVATE_NETWORK_HOST:43815"><option value="http://PRIVATE_NETWORK_HOST:43813"></datalist></label></div><p><button id="start" onclick="startRun()">启动导航任务</button> <button id="pause" onclick="pauseRun()">停止任务</button></p><div class="row"><button id="teleopEnable" onclick="toggleTeleop()">启用网页键盘</button><label>线速度 <input id="teleopLinear" type="number" min="0.05" max="0.5" step="0.05" value="0.5"></label><label>角速度 <input id="teleopAngular" type="number" min="0.05" max="0.5" step="0.05" value="0.5"></label></div><p><span class="teleopKey">W</span>/<span class="teleopKey">S</span> 前后　<span class="teleopKey">A</span>/<span class="teleopKey">D</span> 转向　<span class="teleopKey">Space</span> 停止　<span id="teleopStatus" class="safe">键盘未启用</span></p><div class="row"><label><input type="checkbox" onchange="toggle('headViews',this.checked)">头部相机</label><label><input type="checkbox" onchange="toggle('depthViews',this.checked)">深度相机</label></div><small>可选择或输入兼容 `/api/init_session`、`/api/navigate` 的模型服务地址。ObjectNav 类别支持自定义输入。</small><div id="message"></div></section></div>
<div class="main"><section class="panel"><b>底盘 RGB + Pixel Goal</b><div class="cameraBox"><img id="chassis_rgb" onload="chassisLoaded()"><canvas id="overlayCanvas"></canvas></div><pre id="command">等待模型输出...</pre></section>
<section class="panel"><div class="row"><b>栅格地图与导航轨迹</b><button onclick="resetMapView()">复位视图</button><small id="mapZoom">100%</small></div><canvas id="map" width="800" height="600"></canvas><div class="legend"><span style="color:#4a8cff">━ A*参考路径</span><span style="color:#45df8a">━ 已走轨迹</span><span style="color:#ffd84a">┄ 模型未来轨迹</span><span style="color:#ff6262">● 机器人</span><span style="color:#ee65ff">● 目标</span><span>滚轮缩放／中键拖动／左键选点</span></div><canvas id="ego" width="800" height="360" onclick="egoClick(event)"></canvas></section></div>
<section class="panel timing"><b>链路耗时（最近一次 / 最近100次平均）</b><table><thead><tr><th>环节</th><th>最近</th><th>平均</th><th>WebSocket + 二进制压缩后的影响</th></tr></thead><tbody id="timingBody"></tbody></table><small>上传/下发为客户端或时钟同步估算；轨迹执行只有实际到达 chunk 末端才记为完成，被下一 chunk 覆盖会标记 interrupted。</small></section>
<div id="headViews" class="optional hidden"><section class="panel">Head RGB<img id="head_rgb"></section></div>
<div id="depthViews" class="optional hidden"><section class="panel">Chassis Depth<img id="chassis_depth"></section><section class="panel">Head Depth<img id="head_depth"></section></div>
<script>
const q=id=>document.getElementById(id);let state={},maps=[],meta=null,mapImage=null,clickedGoal=null,referencePath=[],planningPromise=Promise.resolve(),planningError=null,clockOffsetS=0,browserImageLagS=null,pendingCaptureStamp=null,teleopEnabled=false,teleopSynced=false,teleopKeys=new Set(),teleopBusy=false,teleopDirty=false,teleopDesired={linear:0,angular:0,active:false},mapView={zoom:1,x:0,y:0,drag:false,moved:false,lastX:0,lastY:0};
async function call(url,opt={}){let r=await fetch(url,opt),j=await r.json();if(!r.ok)throw Error(j.detail||r.statusText);return j}
function toggle(id,on){q(id).classList.toggle('hidden',!on)}
function updateSamplingUi(){let fixed=q('samplingMode').value==='fixed_count';q('fixedCount').disabled=!fixed;q('spacingM').disabled=fixed}
function updateTaskUi(){let objectnav=q('taskType').value==='objectnav';q('objectCategoryLabel').classList.toggle('hidden',!objectnav);q('pointNavPanel').classList.toggle('hidden',objectnav);if(objectnav){clickedGoal=null;referencePath=[];q('path').value='[]';planningError=null;planningPromise=Promise.resolve();q('message').textContent='ObjectNav 只向模型发送物体类别；不使用地图目标、参考路径或距离停止条件';drawMap()}}
async function loadRuntimeConfig(){let c=await call('/api/runtime_config');if(!q('serviceUrl').value)q('serviceUrl').value=c.service_url||''}
async function loadMaps(){maps=await call('/api/maps');q('mapSelect').innerHTML=maps.map(m=>`<option value="${m.id}">${m.id}${m.localization_map?'（当前定位）':''}</option>`).join('');let active=maps.find(m=>m.localization_map);if(active)q('mapSelect').value=active.id;if(maps.length)selectMap()}
function resetMapView(){mapView={zoom:1,x:0,y:0,drag:false,moved:false,lastX:0,lastY:0};q('mapZoom').textContent='100%';drawMap()}
function selectMap(){meta=maps.find(m=>m.id===q('mapSelect').value);mapImage=new Image();mapImage.onload=()=>{q('map').width=mapImage.naturalWidth;q('map').height=mapImage.naturalHeight;resetMapView()};mapImage.src='/api/maps/'+encodeURIComponent(meta.id)+'/image?t='+Date.now();clickedGoal=null}
function mapCanvasPoint(e){let c=q('map'),r=c.getBoundingClientRect(),scale=Math.min(r.width/c.width,r.height/c.height),shownW=c.width*scale,shownH=c.height*scale,padX=(r.width-shownW)/2,padY=(r.height-shownH)/2;return[(e.clientX-r.left-padX)/scale,(e.clientY-r.top-padY)/scale]}
function mapImagePoint(e){let p=mapCanvasPoint(e);return[(p[0]-mapView.x)/mapView.zoom,(p[1]-mapView.y)/mapView.zoom]}
function mapClick(e){if(mapView.moved){mapView.moved=false;return}if(q('taskType').value==='objectnav'){q('message').textContent='ObjectNav 不使用栅格地图目标点';return}if((state.pose_frame||'odom')!=='map'){q('message').textContent='定位未就绪：当前不能把 odom 位姿投影到栅格地图，请在下方 Ego 视图选点';return}let [px,py]=mapImagePoint(e);if(!meta||px<0||py<0||px>=meta.width||py>=meta.height)return;let res=meta.resolution,yaw=meta.origin[2],mx=px*res,my=(meta.height-1-py)*res;clickedGoal=[meta.origin[0]+Math.cos(yaw)*mx-Math.sin(yaw)*my,meta.origin[1]+Math.sin(yaw)*mx+Math.cos(yaw)*my,0];q('goalHelp').textContent=`地图目标 world=(${clickedGoal[0].toFixed(2)}, ${clickedGoal[1].toFixed(2)}, 0)，正在规划`;drawMap();planClickedGoal()}
function egoClick(e){let c=q('ego'),r=c.getBoundingClientRect(),px=(e.clientX-r.left)*c.width/r.width,py=(e.clientY-r.top)*c.height/r.height,scale=egoScale(c),ox=c.width/2,oy=c.height*.78,h=pts(state.pose_history),rp=robotPose(),base=h.length?h[0]:[rp?rp[0]:0,rp?rp[1]:0,robotYaw()],f0=(oy-py)/scale,l0=(ox-px)/scale,y0=base[2]||0;clickedGoal=[base[0]+Math.cos(y0)*f0-Math.sin(y0)*l0,base[1]+Math.sin(y0)*f0+Math.cos(y0)*l0,0];let p=robotPose(),yaw=robotYaw(),dx=clickedGoal[0]-p[0],dy=clickedGoal[1]-p[1];q('forward').value=(Math.cos(yaw)*dx+Math.sin(yaw)*dy).toFixed(2);q('left').value=(-Math.sin(yaw)*dx+Math.cos(yaw)*dy).toFixed(2);referencePath=[clickedGoal];q('path').value=JSON.stringify(referencePath);q('message').textContent='已选择相对任务起点的单点目标；Ego 模式不运行 A*';drawMap()}
function robotPose(){return state.pose&&state.pose.position}function robotYaw(){let r=state.pose&&state.pose.rotation;if(!r)return 0;return Math.atan2(2*(r[3]*r[2]+r[0]*r[1]),1-2*(r[1]*r[1]+r[2]*r[2]))}
async function makePlan(goal){let p=robotPose();if(!p)throw Error('尚未收到机器人 pose');if(!meta)throw Error('请选择地图');let frame=state.pose_frame||'odom',backend=q('planningBackend').value,mode=q('samplingMode').value,fixedCount=+q('fixedCount').value,spacingM=+q('spacingM').value;let j=await call('/api/plan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({map_id:meta.id,start:p,goal,backend,frame_id:frame,sampling_mode:mode,fixed_count:fixedCount,spacing_m:spacingM})});referencePath=j.reference_path;q('path').value=JSON.stringify(referencePath);drawMap();let desc=mode==='fixed_count'?`固定点数 ${fixedCount}`:`固定距离 ${spacingM}m`,raw=j.raw_path||{},snap=raw.start_snap_m||raw.goal_snap_m?`；起/终点吸附 ${(raw.start_snap_m||0).toFixed(2)}/${(raw.goal_snap_m||0).toFixed(2)}m`:'';q('message').textContent=j.backend==='direct_goal'?'已直接使用目标单点作为 reference_path':j.fallback?`规划失败，已使用目标单点作为参考路径：${j.planning_error||'未知错误'}`:`${j.backend==='static_grid'?'静态栅格 A*':'Nav2'} 原始路径 ${raw.count||0} 点；按${desc}采样为 ${referencePath.length} 点${snap}`}
function beginPlanning(goal){planningError=null;q('start').disabled=true;q('planButton').disabled=true;q('message').textContent='正在生成参考路径…';planningPromise=makePlan(goal).catch(e=>{planningError=e;q('message').textContent=e;throw e}).finally(()=>{q('start').disabled=false;q('planButton').disabled=false});return planningPromise}
async function planClickedGoal(){if(!clickedGoal){q('message').textContent='请先在地图上点击目标';return}try{await beginPlanning(clickedGoal)}catch(e){}}
async function planRobotGoal(){try{let p=robotPose(),yaw=robotYaw(),f=+q('forward').value,l=+q('left').value;if(!p)throw Error('尚未收到 pose');clickedGoal=[p[0]+Math.cos(yaw)*f-Math.sin(yaw)*l,p[1]+Math.sin(yaw)*f+Math.cos(yaw)*l,0];if((state.pose_frame||'odom')==='map')await beginPlanning(clickedGoal);else{referencePath=[clickedGoal];q('path').value=JSON.stringify(referencePath);q('message').textContent='定位未启动：已生成单点 odom/Ego 目标';drawMap()}}catch(e){q('message').textContent=e}}
    async function applyTrajectoryScale(){let trajectoryScale=+q('trajectoryScale').value;if(!Number.isFinite(trajectoryScale))throw Error('模型轨迹放大必须是有限数字');let j=await call('/api/trajectory_scale',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({trajectory_scale:trajectoryScale})});return j.trajectory_scale}
    async function startRun(){try{q('start').disabled=true;let taskType=q('taskType').value,goalCategory=q('objectCategory').value.trim(),serviceUrl=q('serviceUrl').value.trim(),p=[];if(taskType==='pointnav'){q('message').textContent='等待参考路径就绪…';await planningPromise;if(planningError)throw planningError;p=JSON.parse(q('path').value)}else if(!goalCategory)throw Error('ObjectNav 必须选择或输入物体类别');setTeleop(false);let trajectoryScale=await applyTrajectoryScale(),trajectoryTracker=q('trajectoryTracker').value;if(taskType==='objectnav'&&!goalCategory)throw Error('ObjectNav 必须选择或输入物体类别');if(!serviceUrl)throw Error('请输入模型服务 IP 和端口');let j=await call('/api/start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({reference_path:p,presampled:true,trajectory_scale:trajectoryScale,trajectory_tracker:trajectoryTracker,task_type:taskType,goal_category:goalCategory||null,service_url:serviceUrl})});q('message').textContent=`${taskType==='objectnav'?'ObjectNav '+goalCategory:'PointNav'} 已启动 PID ${j.pid}；模型 ${serviceUrl}`}catch(e){q('message').textContent=e}finally{q('start').disabled=false}}
async function pauseRun(){try{q('message').textContent='正在停止导航任务…';let j=await call('/api/pause',{method:'POST'});q('message').textContent='客户端已停止，当前导航任务已取消'}catch(e){q('message').textContent=e}}
function typingTarget(t){return t&&(t.isContentEditable||['INPUT','TEXTAREA','SELECT'].includes(t.tagName))}
function teleopVector(){let ls=Math.min(.5,Math.max(.05,+q('teleopLinear').value||.5)),as=Math.min(.5,Math.max(.05,+q('teleopAngular').value||.5));return{linear:(teleopKeys.has('w')?ls:0)-(teleopKeys.has('s')?ls:0),angular:(teleopKeys.has('a')?as:0)-(teleopKeys.has('d')?as:0),active:teleopEnabled}}
async function flushTeleop(){if(teleopBusy)return;teleopBusy=true;do{teleopDirty=false;let cmd={...teleopDesired};try{await call('/api/teleop',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(cmd)});q('teleopStatus').textContent=cmd.active?`已启用 v=${cmd.linear.toFixed(2)} w=${cmd.angular.toFixed(2)}`:'键盘未启用';q('teleopStatus').className=cmd.active?'danger':'safe'}catch(e){q('teleopStatus').textContent='键盘错误: '+e.message;q('teleopStatus').className='danger';teleopEnabled=false;q('teleopEnable').classList.remove('active')}}while(teleopDirty);teleopBusy=false}
function queueTeleop(cmd=teleopVector()){teleopDesired=cmd;teleopDirty=true;flushTeleop()}
function setTeleop(on){teleopEnabled=!!on;teleopKeys.clear();q('teleopEnable').classList.toggle('active',teleopEnabled);q('teleopEnable').textContent=teleopEnabled?'关闭网页键盘':'启用网页键盘';queueTeleop({linear:0,angular:0,active:teleopEnabled})}
function toggleTeleop(){setTeleop(!teleopEnabled)}
document.addEventListener('keydown',e=>{if(!teleopEnabled||typingTarget(e.target))return;let k=e.key.toLowerCase();if(k===' '){e.preventDefault();teleopKeys.clear();queueTeleop({linear:0,angular:0,active:true});return}if(['w','a','s','d'].includes(k)){e.preventDefault();teleopKeys.add(k);queueTeleop()}})
document.addEventListener('keyup',e=>{let k=e.key.toLowerCase();if(teleopEnabled&&['w','a','s','d'].includes(k)){e.preventDefault();teleopKeys.delete(k);queueTeleop()}})
window.addEventListener('blur',()=>{if(teleopEnabled){teleopKeys.clear();queueTeleop({linear:0,angular:0,active:true})}});document.addEventListener('visibilitychange',()=>{if(document.hidden&&teleopEnabled){teleopKeys.clear();queueTeleop({linear:0,angular:0,active:true})}});setInterval(()=>{if(teleopEnabled)queueTeleop()},80)
function resizeOverlay(){let im=q('chassis_rgb'),c=q('overlayCanvas');if(im.naturalWidth){c.width=im.naturalWidth;c.height=im.naturalHeight;drawPixelGoal()}}
function chassisLoaded(){resizeOverlay();if(pendingCaptureStamp!=null){browserImageLagS=Math.max(0,Date.now()/1000+clockOffsetS-pendingCaptureStamp);drawTiming()}}
function seconds(v){return typeof v==='number'&&isFinite(v)?`${(v*1000).toFixed(v<0.01?1:0)} ms`:'—'}
function bytes(v){return typeof v==='number'&&isFinite(v)?`${(v/1048576).toFixed(2)} MB`:'—'}
function drawTiming(){let t=state.timing||{},last=t.last||{},avg=t.average||{},plan=(state.planned_path||{}).timing||{},exec=t.trajectory_execution_last||{};let rows=[
['图像到网页显示',seconds(browserImageLagS),'—','WebSocket推送可去掉0~200ms轮询等待'],
['参考轨迹规划',seconds(plan.api_total_s||plan.total_s),'—','优先改长驻 ROS client；协议对 Nav2 搜索无影响'],
['图像预处理+编码',seconds((last.preprocess_s||0)+(last.encode_s||0)),seconds((avg.preprocess_s||0)+(avg.encode_s||0)),'二进制不减少图像处理；可异步/并行编码'],
['上传发送',seconds(last.upload_estimate_s??last.upload_send_s),seconds(avg.upload_estimate_s??avg.upload_send_s),`移除 Base64 约33%膨胀；当前 ${bytes(last.request_bytes)}`],
['服务端解码',seconds(last.server_decode_s),seconds(avg.server_decode_s),'二进制帧可省 Base64/JSON 解码'],
['模型推理',seconds(last.model_inference_s),seconds(avg.model_inference_s),'基本不变，仍通常是主要瓶颈'],
['HTTP往返',seconds(last.http_roundtrip_s),seconds(avg.http_roundtrip_s),'长连接已复用；WebSocket主要减少封装和轮询'],
['响应下发',seconds(last.download_estimate_s??last.download_s),seconds(avg.download_estimate_s??avg.download_s),`响应很小；当前 ${bytes(last.response_bytes)}`],
['轨迹发布',seconds(last.trajectory_dispatch_s),seconds(avg.trajectory_dispatch_s),'基本不变（ROS本地发布）'],
['轨迹执行到末端',seconds(exec.trajectory_execution_s),seconds(avg.trajectory_execution_s),exec.status||'等待真实完成样本']];q('timingBody').innerHTML=rows.map(r=>`<tr><td>${r[0]}</td><td>${r[1]}</td><td>${r[2]}</td><td>${r[3]}</td></tr>`).join('')}
function drawPixelGoal(){let c=q('overlayCanvas'),x=c.getContext('2d'),cmd=state.parsed_command||{},pg=cmd.pixel_goal;x.clearRect(0,0,c.width,c.height);if(pg&&pg.length>=2){x.strokeStyle='#ff3030';x.lineWidth=4;x.beginPath();x.arc(pg[0],pg[1],14,0,Math.PI*2);x.stroke();x.beginPath();x.moveTo(pg[0]-22,pg[1]);x.lineTo(pg[0]+22,pg[1]);x.moveTo(pg[0],pg[1]-22);x.lineTo(pg[0],pg[1]+22);x.stroke();x.fillStyle='#ff3030';x.font='18px sans-serif';x.fillText(`pixel_goal (${pg[0]},${pg[1]})`,pg[0]+18,pg[1]-18)}let tr=pts(cmd.trajectory);if(tr.length){let w=Math.max(150,c.width*.28),h=Math.max(120,c.height*.28),left=c.width-w-12,top=12,pad=18,maxF=Math.max(.5,...tr.map(p=>Math.abs(p[0]))),maxL=Math.max(.5,...tr.map(p=>Math.abs(p[1]))),scale=Math.min((h-2*pad)/maxF,(w-2*pad)/(2*maxL));x.fillStyle='rgba(5,10,18,.78)';x.fillRect(left,top,w,h);x.strokeStyle='#7f93aa';x.lineWidth=2;x.strokeRect(left,top,w,h);x.fillStyle='#e8edf5';x.font='14px sans-serif';x.fillText('模型未来轨迹',left+8,top+17);let cv=p=>[left+w/2-p[1]*scale,top+h-pad-p[0]*scale];x.strokeStyle='#ffd84a';x.lineWidth=3;x.setLineDash([7,5]);x.beginPath();[[0,0],...tr].forEach((p,i)=>{let z=cv(p);i?x.lineTo(...z):x.moveTo(...z)});x.stroke();x.setLineDash([]);x.fillStyle='#ff6262';x.beginPath();x.arc(...cv([0,0]),5,0,Math.PI*2);x.fill()}}
function pts(a){return(a||[]).filter(p=>Array.isArray(p)&&p.length>=2&&isFinite(p[0])&&isFinite(p[1]))}function worldPixel(p){let yaw=meta.origin[2],dx=p[0]-meta.origin[0],dy=p[1]-meta.origin[1],mx=(Math.cos(yaw)*dx+Math.sin(yaw)*dy)/meta.resolution,my=(-Math.sin(yaw)*dx+Math.cos(yaw)*dy)/meta.resolution;return[mx,meta.height-1-my]}
function futureWorld(){let p=robotPose(),yaw=robotYaw(),local=pts(state.parsed_command&&state.parsed_command.trajectory);return p?local.map(v=>[p[0]+Math.cos(yaw)*v[0]-Math.sin(yaw)*v[1],p[1]+Math.sin(yaw)*v[0]+Math.cos(yaw)*v[1]]):[]}
function egoBasis(){let h=pts(state.pose_history),p=robotPose();return h.length?h[0]:p?[p[0],p[1],robotYaw()]:[0,0,0]}function toInitialEgo(p){let b=egoBasis(),dx=p[0]-b[0],dy=p[1]-b[1],co=Math.cos(b[2]||0),si=Math.sin(b[2]||0);return[co*dx+si*dy,-si*dx+co*dy]}function egoScale(c){let values=[...pts(state.pose_history).map(toInitialEgo),...pts(referencePath.length?referencePath:state.reference_path).map(toInitialEgo),...futureWorld().map(toInitialEgo)];if(clickedGoal)values.push(toInitialEgo(clickedGoal));let span=Math.max(3,...values.flatMap(p=>[Math.abs(p[0]),Math.abs(p[1])]))+.5;return Math.min(c.width/(2*span),c.height/(1.55*span))}
function drawRobot(x,z,yaw,scale){x.save();x.translate(z[0],z[1]);/* The triangle asset points up, while ROS yaw=0 points along map +X (right). */x.rotate(Math.PI/2-yaw);x.fillStyle='#ff6262';x.beginPath();x.moveTo(0,-Math.max(12,scale*.18));x.lineTo(-Math.max(8,scale*.11),Math.max(9,scale*.13));x.lineTo(Math.max(8,scale*.11),Math.max(9,scale*.13));x.closePath();x.fill();x.restore()}
function drawEgo(c,x){let scale=egoScale(c),ox=c.width/2,oy=c.height*.78,b=egoBasis(),hist=pts(state.pose_history).map(toInitialEgo),ref=pts(referencePath.length?referencePath:state.reference_path).map(toInitialEgo),future=futureWorld().map(toInitialEgo),p=robotPose(),cur=p?toInitialEgo(p):[0,0],relativeYaw=robotYaw()-(b[2]||0);x.fillStyle='#0b1119';x.fillRect(0,0,c.width,c.height);x.strokeStyle='#314158';x.lineWidth=1;let meters=Math.ceil(Math.max(c.width,c.height)/scale);for(let m=-meters;m<=meters;m++){x.beginPath();x.moveTo(ox-m*scale,0);x.lineTo(ox-m*scale,c.height);x.stroke();x.beginPath();x.moveTo(0,oy-m*scale);x.lineTo(c.width,oy-m*scale);x.stroke()}function cv(v){return[ox-v[1]*scale,oy-v[0]*scale]}function line(a,color,dash=[]){if(!a.length)return;x.strokeStyle=color;x.lineWidth=Math.max(3,scale*.055);x.setLineDash(dash);x.beginPath();a.forEach((v,i)=>{let z=cv(v);i?x.lineTo(...z):x.moveTo(...z)});x.stroke();x.setLineDash([])}line(ref,'#4a8cff');line(hist,'#45df8a');line([cur,...future],'#ffd84a',[14,9]);drawRobot(x,cv(cur),relativeYaw,scale);if(clickedGoal){let g=cv(toInitialEgo(clickedGoal));x.fillStyle='#ee65ff';x.beginPath();x.arc(...g,Math.max(7,scale*.1),0,Math.PI*2);x.fill()}x.fillStyle='#d8e2ef';x.font=Math.max(16,c.width/60)+'px sans-serif';x.fillText('任务起点坐标系：上=forward，左=left；机器人会实时移动',18,28)}
function drawMap(){let c=q('map'),x=c.getContext('2d'),ego=q('ego');x.setTransform(1,0,0,1,0,0);x.clearRect(0,0,c.width,c.height);x.setTransform(mapView.zoom,0,0,mapView.zoom,mapView.x,mapView.y);if(mapImage)x.drawImage(mapImage,0,0,c.width,c.height);if((state.pose_frame||'odom')!=='map'){ego.classList.remove('hidden');drawEgo(ego,ego.getContext('2d'));x.setTransform(1,0,0,1,0,0);x.fillStyle='rgba(0,0,0,.72)';x.fillRect(0,0,c.width,72);x.fillStyle='#ffcc66';x.font=Math.max(18,c.width/45)+'px sans-serif';x.fillText('定位未就绪：显示栅格图，但暂不叠加机器人或接受地图目标',18,45);return}ego.classList.add('hidden');if(!meta){x.setTransform(1,0,0,1,0,0);return}function line(a,color,dash=[]){a=pts(a);if(!a.length)return;x.strokeStyle=color;x.lineWidth=Math.max(2,c.width/500)/mapView.zoom;x.setLineDash(dash.map(v=>v/mapView.zoom));x.beginPath();a.forEach((p,i)=>{let z=worldPixel(p);i?x.lineTo(...z):x.moveTo(...z)});x.stroke();x.setLineDash([])}line(referencePath.length?referencePath:state.reference_path,'#4a8cff');line(state.pose_history,'#45df8a');line(futureWorld(),'#ffd84a',[12,8]);let p=robotPose();if(p){let z=worldPixel(p);drawRobot(x,z,robotYaw()-meta.origin[2],Math.max(45,c.width/15)/mapView.zoom)}if(clickedGoal){let z=worldPixel(clickedGoal);x.fillStyle='#ee65ff';x.beginPath();x.arc(...z,8/mapView.zoom,0,Math.PI*2);x.fill()}x.setTransform(1,0,0,1,0,0)}
const mapCanvas=q('map');mapCanvas.addEventListener('wheel',e=>{e.preventDefault();let p=mapCanvasPoint(e),old=mapView.zoom,next=Math.min(8,Math.max(.5,old*Math.exp(-e.deltaY*.0015)));mapView.x=p[0]-(p[0]-mapView.x)*next/old;mapView.y=p[1]-(p[1]-mapView.y)*next/old;mapView.zoom=next;q('mapZoom').textContent=Math.round(next*100)+'%';drawMap()},{passive:false});mapCanvas.addEventListener('auxclick',e=>{if(e.button===1)e.preventDefault()});mapCanvas.addEventListener('pointerdown',e=>{if(e.button===0){mapClick(e);return}if(e.button!==1)return;e.preventDefault();let p=mapCanvasPoint(e);mapView.drag=true;mapView.lastX=p[0];mapView.lastY=p[1];mapCanvas.setPointerCapture(e.pointerId);mapCanvas.classList.add('dragging')});mapCanvas.addEventListener('pointermove',e=>{if(!mapView.drag)return;let p=mapCanvasPoint(e);mapView.x+=p[0]-mapView.lastX;mapView.y+=p[1]-mapView.lastY;mapView.lastX=p[0];mapView.lastY=p[1];drawMap()});mapCanvas.addEventListener('pointerup',()=>{mapView.drag=false;mapCanvas.classList.remove('dragging')});mapCanvas.addEventListener('pointercancel',()=>{mapView.drag=false;mapCanvas.classList.remove('dragging')});
    q('trajectoryScale').addEventListener('change',async()=>{try{let s=await applyTrajectoryScale();q('message').textContent=`模型轨迹放大已更新为 ${s}x`}catch(e){q('message').textContent=e}});
    async function poll(){try{let t0=Date.now()/1000,statusPromise=call('/api/status'),nextState=await call('/api/state'),t1=Date.now()/1000,st=await statusPromise;if(typeof nextState.served_at==='number')clockOffsetS=nextState.served_at-(t0+t1)/2;state=nextState;if(!q('trajectoryScale').matches(':focus')&&typeof state.trajectory_scale==='number')q('trajectoryScale').value=state.trajectory_scale;if(!q('trajectoryTracker').matches(':focus')&&['vendor','mpc'].includes(state.trajectory_tracker))q('trajectoryTracker').value=state.trajectory_tracker;if(!teleopSynced){teleopSynced=true;teleopEnabled=!!st.manual_override_active;q('teleopEnable').classList.toggle('active',teleopEnabled);q('teleopEnable').textContent=teleopEnabled?'关闭网页键盘':'启用网页键盘';q('teleopStatus').textContent=teleopEnabled?'键盘接管中（速度为零）':'键盘未启用';q('teleopStatus').className=teleopEnabled?'danger':'safe'}q('proc').textContent=st.running?(st.manual_override_active?'键盘接管 · 模型仅推理 PID ':(st.mode==='navigate'?'导航运行 PID ':'传感器观察 PID '))+st.pid:'客户端未运行';let p=robotPose(),frame=state.pose_frame||'odom',dist=state.goal_distance_m;q('pose').textContent=p?`${frame} pose=(${p[0].toFixed(2)}, ${p[1].toFixed(2)}), yaw=${(robotYaw()*180/Math.PI).toFixed(1)}° | ${state.task_status||''}${dist==null?'':` | 距目标 ${dist.toFixed(2)}m / 成功阈值 ${state.success_distance_m}m`} | 跟踪器 ${state.trajectory_tracker||'vendor'} | 轨迹放大 ${state.trajectory_scale??1}x`:'';if(frame!=='map')q('goalHelp').textContent='Ego模式：网格以任务起点为原点，机器人会相对起点实时移动；点击网格选择单点目标。';q('command').textContent=JSON.stringify(state.parsed_command||{waiting:true},null,2);let t=Date.now();pendingCaptureStamp=state.sensor_stamps&&state.sensor_stamps.chassis_rgb;q('chassis_rgb').src='/api/image/chassis_rgb?t='+t;if(!q('headViews').classList.contains('hidden'))q('head_rgb').src='/api/image/head_rgb?t='+t;if(!q('depthViews').classList.contains('hidden')){q('chassis_depth').src='/api/image/chassis_depth?t='+t;q('head_depth').src='/api/image/head_depth?t='+t}drawPixelGoal();drawMap();drawTiming()}catch(e){q('message').textContent=e}setTimeout(poll,200)}updateSamplingUi();updateTaskUi();loadRuntimeConfig();loadMaps();drawTiming();poll();
</script></body></html>"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8091)
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
