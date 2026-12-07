"""Explicit, auditable topic categories. Never expand selection to rosbag -a."""
from __future__ import annotations

import math
from typing import Any

GROUPS = [
    {"id": "nav_rgb", "label": "导航 RGB", "description": "头部、胸部、底盘图像", "default": True},
    {"id": "nav_depth", "label": "导航深度", "description": "头部、底盘深度图", "default": True},
    {"id": "calibration", "label": "相机标定", "description": "导航相机 CameraInfo", "default": True},
    {"id": "base_localization", "label": "定位与 TF", "description": "odom、定位位姿、TF；共享 TF 可能包含机械臂坐标", "default": True},
    {"id": "lidar_imu", "label": "雷达与 IMU", "description": "点云、惯性测量；点云体积较大", "default": True},
    {"id": "head_lift", "label": "头部与升降", "description": "相机动态几何相关关节状态和指令", "default": True},
    {"id": "nav_control", "label": "导航控制与轨迹", "description": "底盘速度、轨迹块及执行反馈", "default": True},
    {"id": "task_metadata", "label": "任务与事件", "description": "任务指令、分段、接管等", "default": True},
    {"id": "wrist_rgb", "label": "腕部 / 夹爪相机", "description": "左右腕图像与相关相机标定", "default": True},
    {"id": "manipulation", "label": "机械臂与夹爪", "description": "双臂/夹爪反馈、控制、全身合并 joint_states", "default": True},
    {"id": "other", "label": "其他配置话题", "description": "未自动分类的话题，启用前请检查清单", "default": True},
]
NAVIGATION_GROUPS = [group["id"] for group in GROUPS if group["default"]]


def classify_topic(name: str, typ: str = "") -> str:
    lower = name.lower()
    if any(token in lower for token in ("/camera1/", "/camera3/", "wrist")):
        return "wrist_rgb"
    if lower == "/joint_states" or any(token in lower for token in ("gripper", "left_arm", "right_arm", "/arm/", "/arm1", "/arm2")) or lower in {"/action_chunk", "/x2robot/action_chunk"}:
        return "manipulation"
    if lower.startswith(("/head/", "/lift/", "/head_", "/lift_")):
        return "head_lift"
    if name in {"/instruction_data", "/distribute_data", "/diversity_data", "/take_over_data"}:
        return "task_metadata"
    if name in {"/tf", "/tf_static", "/odom", "/tracked_pose"} or typ == "nav_msgs/msg/Odometry":
        return "base_localization"
    if "trajectory_chunk" in lower or lower.endswith("cmd_vel"):
        return "nav_control"
    if typ in {"sensor_msgs/msg/PointCloud2", "sensor_msgs/msg/Imu", "sensor_msgs/msg/LaserScan"}:
        return "lidar_imu"
    if typ == "sensor_msgs/msg/CameraInfo" or lower.endswith("camera_info"):
        return "calibration"
    if typ in {"sensor_msgs/msg/Image", "sensor_msgs/msg/CompressedImage"}:
        return "nav_depth" if "depth" in lower else "nav_rgb"
    return "other"


def validate_selection(groups: Any, duration_seconds: Any = 0) -> tuple[list[str], float]:
    valid = {group["id"] for group in GROUPS}
    if not isinstance(groups, list) or not groups or any(not isinstance(item, str) or item not in valid for item in groups):
        raise RuntimeError("请选择有效的话题分类，至少选择一类")
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, (int, float)):
        raise RuntimeError("定时时长必须是秒数，0 表示手动结束")
    duration = float(duration_seconds)
    if not math.isfinite(duration) or duration < 0 or duration > 86400:
        raise RuntimeError("定时时长须在 0 到 86400 秒之间")
    # Task metadata by itself cannot reconstruct a navigation episode. Keep
    # at least one sensor, pose, control, or calibration group selected.
    data_groups = valid - {"task_metadata"}
    if not (set(groups) & data_groups):
        raise RuntimeError("cannot record task metadata only; select a sensor or motion group")
    return [group["id"] for group in GROUPS if group["id"] in groups], duration


def build_catalog(rows: list[dict[str, Any]], groups: list[str] | None = None) -> list[dict[str, Any]]:
    chosen = set(NAVIGATION_GROUPS if groups is None else groups)
    return [{**row, "category": classify_topic(row["topic"], row.get("type", "")),
             "selected": classify_topic(row["topic"], row.get("type", "")) in chosen} for row in rows]
