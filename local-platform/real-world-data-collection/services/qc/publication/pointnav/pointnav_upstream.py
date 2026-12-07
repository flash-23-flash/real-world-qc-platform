#!/usr/bin/env python
"""Generate and visualize farthest-visible pixel-goal, local_goal, prompt annotations.

This script is intentionally small and self-contained so the projection and
visibility steps can be reused when building an offline annotation pipeline.
It reads one LeRobot-style VLN episode, projects future camera positions into
the current look-down image, filters them with the depth map, and writes one
image per step for inspection.

批量模式（--scene-root）：递归找出 root 下所有含 meta/episodes.jsonl 的 scene，
用进程池按 scene 并行，**就地**把标注写回每个 scene 自己的 parquet（不做副本），
最后汇总一份全局报告。注意这会修改原始数据，跑之前确认 root 指对了。
"""

# ============================================================================
# 运行命令（PY 换成你自己的解释器；路径按需改）
#
# PY=/path/to/venv/bin/python
# SCRIPT=scripts/dataset_converters/real_robot_data_auto_labeling_pipeline.py
#
# ---- 1) 批量：就地标注 PointNav 整个目录（108 个 scene，会覆盖原始 parquet）----
#   $PY $SCRIPT \
#       --scene-root /path/to/episodes/PointNav \
#       --scene-workers 16 \
#       --write-parquet \
#       --report-dir ./autolabel_reports
#   说明：
#     - 批量模式默认 --no-frame-artifacts，只写 parquet，不在原始数据里产生
#       frame_*/annotation.json（108 scene × 上千帧 = 十几万个小目录，CPFS 很慢）
#     - 报告只写到 --report-dir：autolabel_report.json（逐 scene 的 visible /
#       fallback / none + 逐相机可用标注数）、failed_scenes.txt
#     - 失败的 scene 只记录，不会去动 meta/episodes.jsonl（删除逻辑已停用）
#     - BLAS 线程已在本文件顶部钉成 1，并行度只用 --scene-workers 调
#     - 参考耗时：3 个 scene / 3 进程约 51s；108 个 scene / 16 进程约 10~15 分钟
#
# ---- 2) 批量试跑：先拿一个日期目录验证，别一上来就全量 ----
#   $PY $SCRIPT \
#       --scene-root /path/to/episodes/PointNav/20260924 \
#       --scene-workers 3 --write-parquet --report-dir ./autolabel_reports
#
# ---- 3) 单 scene：带逐帧标注 json + summary（默认就开，用于核对）----
#   $PY $SCRIPT \
#       --scene-dir /path/to/vln_real_robot_pointnav_..._s0000_internnav_v2 \
#       --workers 1 --write-parquet
#
# ---- 4) 单帧可视化：产出 00_rgb / 01_depth / 02_bev / 03_candidates / 04_selected ----
#   $PY $SCRIPT \
#       --scene-dir /path/to/<scene> \
#       --frame 0 2 --save-images --workers 1
#
# ---- 5) 换驱动相机 / 跟随相机（默认 head 选帧、chassis 复用同一帧号）----
#   $PY $SCRIPT --scene-dir /path/to/<scene> \
#       --goal-camera head --project-cameras chassis,chest --write-parquet
#
# 其它常用开关：
#   --depth-sample-radius 4   可见性判据按 9x9 窗口取有效深度的中位数（默认 0=单点）。
#                             真机 depth 是稀疏点阵，单点取值 90%+ 落空洞；实测能选出
#                             目标的帧 65%->97%，目标距离中位数 3.37m->4.08m。
#                             换值会改变标注分布，同一批数据必须统一，混用要全量重跑。
#   --fallback-steps 40   没有可见点时，退化成「当前帧往后第 N 步」
#                         注意：这个参数只对 goal_source='fallback_no_depth' 有意义。
#                         实测 20261021 这批数据里 fallback 几乎全是 'fallback_no_fov'
#                         （未来轨迹整条在视野外，原地转身/静止导致），N 从 20 扫到 300
#                         命中率都在个位数，调它救不回来。要提覆盖率得从别处入手。
#   --max-horizon 100     每帧往后看多少步作为候选
#   --depth-tolerance 0.25 遮挡判据容差（米）
# ============================================================================

from __future__ import annotations

import argparse
import io
import json
import logging
import tarfile
import tempfile
import traceback
import threading
from dataclasses import dataclass
import copy as _copy
import os
from pathlib import Path
from typing import Iterable
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed

# 必须在 import numpy 之前设：这里全是 3x3/4x4 的小矩阵运算，多线程 BLAS 只有调度
# 开销没有收益（实测单 scene 1m02s → 40s，sys 时间 157s → 2s）。批量模式下每个
# 进程再各自拉一堆 BLAS 线程互相抢核会更糟。
for _thread_env in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_thread_env, "1")

import numpy as np
import pandas as pd
import random
import pyarrow.parquet as pq
from PIL import Image, ImageDraw


@dataclass
class Candidate:
    frame_id: int
    pixel: tuple[float, float] | None
    camera_depth: float | None
    metric_distance: float
    image_depth: float | None
    in_frame: bool
    visible: bool
    local_goal: tuple[float, float] | None


@dataclass
class FrameSelection:
    """驱动相机（head）为某一当前帧选出来的未来帧，供所有相机共用。

    goal / nearest / mid 存的是**绝对帧号**而不是像素：像素是相机相关的，帧号不是，
    所以跟随相机（chassis）只要把同一个帧号的机器人位置投到自己的像素系里，两路
    pixel goal 就必然指向同一个物理位置。
    """

    frame: int
    goal_frame_id: int | None
    nearest_frame_id: int | None
    mid_frame_id: int | None
    local_goal: tuple[float, float]
    # 'visible' | 'fallback_no_fov' | 'fallback_no_depth' | 'none'
    # 两个 fallback_* 产出目标的方式完全一样，区别只在**为什么**没能走可见性路径：
    #   fallback_no_fov   未来轨迹没有一个点投进画面（转身/静止时的几何死角）
    #   fallback_no_depth 点在画面内，但采到的深度全是 0（真机 depth 只有 ~4% 有效像素）
    # 历史上这两者都叫 'fallback'，下游没法区分，实测前者占压倒多数。
    source: str
    visible_count: int
    candidate_count: int
    in_frame_count: int  # 投影落在画面内的候选数（不要求深度有效）
    depth_hit_count: int  # 落在画面内且深度非 0 的候选数


class EpisodeSource:
    def __init__(self, scene_dir: Path | None, tar_path: Path | None, scene_id: str | None):
        self.scene_dir = scene_dir
        self.tar_path = tar_path
        self.scene_id = scene_id or (scene_dir.name if scene_dir else tar_path.stem.replace(".tar", ""))
        self._tar: tarfile.TarFile | None = None

    def __enter__(self) -> "EpisodeSource":
        if self.tar_path:
            self._tar = tarfile.open(self.tar_path, "r:gz")
        return self

    def __exit__(self, *exc_info) -> None:
        if self._tar:
            self._tar.close()

    def _read_bytes(self, rel_path: str) -> bytes:
        if self.scene_dir:
            return (self.scene_dir / rel_path).read_bytes()
        assert self._tar is not None
        member_name = f"{self.scene_id}/{rel_path}"
        member = self._tar.getmember(member_name)
        fileobj = self._tar.extractfile(member)
        if fileobj is None:
            raise FileNotFoundError(member_name)
        return fileobj.read()

    def read_parquet(self, episode_index: int):
        chunk = episode_index // 1000
        rel_path = f"data/chunk-{chunk:03d}/episode_{episode_index:06d}.parquet"
        return pq.read_table(io.BytesIO(self._read_bytes(rel_path))).to_pandas()

    def read_image(self, episode_index: int, frame_id: int, setting: str, kind: str) -> Image.Image:
        chunk = episode_index // 1000
        suffix = "jpg" if kind == "rgb" else "png"
        rel_path = (
            f"videos/chunk-{chunk:03d}/observation.images.{kind}.{setting}/"
            f"episode_{episode_index:06d}_{frame_id}.{suffix}"
        )
        return Image.open(io.BytesIO(self._read_bytes(rel_path)))


    def load_camera_config(self, camera_name: str) -> tuple[float | None, list[float], int, int]:
        camera_config_path = Path(self.scene_dir / f"meta/camera_config.json")
        camera_config = json.loads(camera_config_path.read_text(encoding="utf-8"))
        for camera in camera_config.get("cameras", []):
            if camera.get("name") == camera_name:
                height_m = camera.get("height_m")
                fx = camera.get("fx")
                fy = camera.get("fy")
                cx = camera.get("cx")
                cy = camera.get("cy")
                height = camera.get("height")
                width  = camera.get("width")
                # 只有内参和图像尺寸是必需的。height_m（相机离地高度）两个调用点都
                # 直接丢弃（`_, camera_intrinsic, ...`），投影全程用的是 pose 里的
                # T_odom_camera，不需要这个标量。个别 scene 的导出里它是 null
                # （如 ObjectNav/20261005/...bb0b36bf161d_s0000），原来会因此整段
                # 失败，没有道理。
                if fx is None or fy is None or cx is None or cy is None:
                    raise ValueError(
                        f"Camera '{camera_name}' must contain fx/fy/cx/cy in {camera_config_path}"
                    )
                if height is None or width is None:
                    raise ValueError(
                        f"Camera '{camera_name}' must contain height/width in {camera_config_path}"
                    )
                return (
                    float(height_m) if height_m is not None else None,
                    [float(fx), float(fy), float(cx), float(cy)],
                    int(height),
                    int(width),
                )
        raise ValueError(f"Camera '{camera_name}' not found in {camera_config_path}")

def as_pose(value) -> np.ndarray:
    return np.asarray([np.asarray(row, dtype=np.float64) for row in value], dtype=np.float64)


def depth_to_meters(depth_image: Image.Image, depth_scale: float) -> np.ndarray:
    depth = np.asarray(depth_image, dtype=np.float32)
    return depth / depth_scale


def get_intrinsic(width: int, height: int, intrinsic_params: list[float] | None = None) -> np.ndarray:
    if intrinsic_params:
        fx, fy, cx, cy = intrinsic_params
    else:
        fx = (width / 2.0) / np.tan(np.deg2rad(hfov_deg / 2.0))
        fy = fx
        cx = (width - 1.0) / 2.0
        cy = (height - 1.0) / 2.0
    return np.array([[fx, 0.0, cx], [0.0, fy, cy], [0.0, 0.0, 1.0]], dtype=np.float64)


def read_jsonl(path):
    with open(path, "r") as f:
        return [json.loads(line) for line in f]


def GetSettings(episode: int, scene_dir: Path | None, tar_scene: Path | None = None, scene_id: str | None = None) -> list[str]:
    chunk_name = f'chunk-{episode // 1000:03d}'
    rgb_suffixes = []
    if scene_dir is not None:
        image_path = Path(scene_dir) / "videos" / chunk_name
        folder_names = [p.name for p in image_path.iterdir() if p.is_dir()]
    else:
        assert tar_scene is not None
        scene_id = scene_id or tar_scene.stem.replace(".tar", "")
        prefix = f"{scene_id}/videos/{chunk_name}/"
        folder_names = set()
        with tarfile.open(tar_scene, "r:gz") as tar:
            for member in tar.getmembers():
                if not member.name.startswith(prefix):
                    continue
                rel_path = member.name[len(prefix) :]
                parts = rel_path.split("/", 1)
                if parts[0]:
                    folder_names.add(parts[0])
        folder_names = sorted(folder_names)

    for name in folder_names:
        if "rgb." in name:
            rgb_suffixes.append(name.split("rgb.", 1)[1])
    return rgb_suffixes


def split_camera_roles(
    settings: list[str], goal_keyword: str, project_keywords: Iterable[str]
) -> tuple[str, list[str]]:
    """把相机分成「驱动相机」和「跟随相机」。

    驱动相机（goal_keyword，默认 head）用自己的 depth 做可见性筛选，选出 pixel goal
    对应的未来帧；跟随相机（project_keywords，默认 chassis）不再自己选帧，直接把驱动
    相机选出的那一帧投影到自己的像素系里。这样两路相机的 pixel goal 指向同一个物理
    位置，relative_goal_frame_id 也天然一致。

    未命中任何关键字的相机（chest 没有 depth、camera_frame* 没有内参）直接跳过，
    不再让整个 episode 失败。
    """
    goal_hits = [s for s in settings if goal_keyword in s]
    if not goal_hits:
        raise ValueError(
            f"没有匹配 --goal-camera='{goal_keyword}' 的相机；可用相机：{settings}"
        )
    if len(goal_hits) > 1:
        raise ValueError(
            f"--goal-camera='{goal_keyword}' 匹配到多路相机 {goal_hits}，请写得更具体"
        )
    goal_setting = goal_hits[0]

    followers: list[str] = []
    for keyword in project_keywords:
        hits = [s for s in settings if keyword in s and s != goal_setting]
        if not hits:
            print(f"[warn] 没有匹配 --project-cameras='{keyword}' 的相机，跳过；可用相机：{settings}")
        followers.extend(h for h in hits if h not in followers)

    skipped = [s for s in settings if s != goal_setting and s not in followers]
    if skipped:
        print(f"[info] 跳过未参与标注的相机：{skipped}")
    return goal_setting, followers


def setting_has_depth(source: EpisodeSource, episode: int, setting: str) -> bool:
    """该相机是否有 depth 流（chest_front 这类只有 RGB 的相机返回 False）。"""
    try:
        source.read_image(episode, 0, setting, "depth")
    except (FileNotFoundError, KeyError):
        return False
    return True


def write_parquet_episode(scene_dir: Path, episode_index: int, df: pd.DataFrame) -> None:
    """就地覆盖源 parquet —— 先写同目录临时文件再 os.replace 原子替换。

    直接 df.to_parquet(源路径) 的话，写到一半进程被打断就会留下一个截断的 parquet，
    而这里的源数据是 SHARE 下的原始导出，没有副本可回滚。同目录临时文件保证
    os.replace 是同一文件系统上的原子 rename，要么旧文件要么新文件，不会有中间态。
    """
    chunk = episode_index // 1000
    rel_path = f"data/chunk-{chunk:03d}/episode_{episode_index:06d}.parquet"
    output_path = scene_dir / rel_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(output_path.name + f".tmp-{os.getpid()}")
    try:
        df.to_parquet(tmp_path, index=False)
        os.replace(tmp_path, output_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def quat_xyzw_to_matrix(qx: float, qy: float, qz: float, qw: float) -> np.ndarray:
    xx, yy, zz = qx * qx, qy * qy, qz * qz
    xy, xz, yz = qx * qy, qx * qz, qy * qz
    wx, wy, wz = qw * qx, qw * qy, qw * qz
    return np.array(
        [
            [1 - 2 * (yy + zz), 2 * (xy - wz), 2 * (xz + wy)],
            [2 * (xy + wz), 1 - 2 * (xx + zz), 2 * (yz - wx)],
            [2 * (xz - wy), 2 * (yz + wx), 1 - 2 * (xx + yy)],
        ],
        dtype=np.float64,
    )


def state_to_pose_matrix(state: np.ndarray) -> np.ndarray:
    px, py, pz, qx, qy, qz, qw = state[:7]
    pose = np.eye(4, dtype=np.float64)
    
    pose[:3, :3] = quat_xyzw_to_matrix(qx, qy, qz, qw)
    pose[:3, 3] = [px, py, pz]
    return pose


def project_world_point(
    T_world_camera: np.ndarray,
    T_world_base: np.ndarray,
    world_position: np.ndarray,
    intrinsic: np.ndarray,
) -> tuple[float | None, float | None, float, float, float]:
    T_camera_world = np.linalg.inv(T_world_camera)
    T_base_world = np.linalg.inv(T_world_base)
    point_world = np.append(world_position, 1.0)
    point_base = T_base_world @ point_world
    point_camera = T_camera_world @ point_world
    x, y, z = point_camera[:3]
    if z <= 1e-6:
        return None, None, float(z), float(point_base[0]), float(point_base[1])
    u = intrinsic[0, 0] * x / z + intrinsic[0, 2]
    v = intrinsic[1, 1] * y / z + intrinsic[1, 2]
    return float(u), float(v), float(z), float(point_base[0]), float(point_base[1])


def sample_depth(depth_m: np.ndarray, u: float, v: float, radius: int = 0) -> float:
    """取 (u,v) 处的深度，单位米；取不到有效值返回 0。

    radius > 0 时取 (2r+1)×(2r+1) 窗口内**有效像素（>0）的中位数**。这台机器人的
    depth 是稀疏点阵（head 有效像素只有 3.7%，纵向每 4~5 个像素才有一个），单点
    最近邻取值有 90%+ 的概率落进空洞，可见性判据因此几乎必然失败。

    窗口全空时直接返回 0，不需要"退回单点"——中心像素本来就在窗口内，窗口里没有
    有效值意味着中心点也必然是 0，退回去拿到的是同一个值。返回 0 后调用方的
    `z <= depth + tol` 判据不成立，该候选算不可见，和原来的行为完全一致。

    取中位数而不是最大值：判据是 z <= depth + tol，取 max 更宽松，窗口跨越物体
    边界（地面 vs 桌腿）时会偏向"看得更远"的那条射线，容易把真被遮挡的点判成可见。
    实测 9×9 中位数已经能让 97% 的帧选出目标（单点 65%，9×9 最大值 98%）。
    """
    h, w = depth_m.shape[:2]
    x = int(np.clip(round(u), 0, w - 1))
    y = int(np.clip(round(v), 0, h - 1))
    if radius <= 0:
        return float(depth_m[y, x])
    patch = depth_m[max(0, y - radius): y + radius + 1, max(0, x - radius): x + radius + 1]
    valid = patch[patch > 0]
    if valid.size == 0:
        return 0.0
    return float(np.median(valid))


def build_candidates(
    camera_poses: list[np.ndarray],
    observation_states: list[np.ndarray],
    start_frame: int,
    depth_m: np.ndarray,
    intrinsic: np.ndarray,
    max_horizon: int,
    depth_tolerance_m: float,
    object_pose: np.ndarray | None,
    depth_sample_radius: int = 0,
) -> tuple[list[Candidate], tuple[float, float], tuple[int, int]]:
    h, w = depth_m.shape[:2]
    current_T_world_camera = camera_poses[start_frame]
    current_T_world_base = state_to_pose_matrix(observation_states[start_frame])
    current_world_position = observation_states[start_frame][:3]
    candidates: list[Candidate] = []
    end_frame = min(len(observation_states), start_frame + max_horizon + 1)

    final_world_position = observation_states[-1][:3]
    _, _, _, final_point_x, final_point_y = project_world_point(
        current_T_world_camera,
        current_T_world_base,
        final_world_position,
        intrinsic,
    )
    
    object_u = -1
    object_v = -1
    # 防御性判空：调用方应该已经滤过 NaN（见 process_episode_setting），这里兜底，
    # 免得 NaN 一路传到像素比较上被静默吞掉。
    if object_pose is not None and np.all(np.isfinite(np.asarray(object_pose, dtype=np.float64))):
        ou, ov, oz, _, _ = project_world_point(current_T_world_camera, current_T_world_base,
                                               object_pose, intrinsic)
        if ou is not None:
            in_frame = 0 <= ou < w and 0 <= ov < h
            image_depth = sample_depth(depth_m, ou, ov, depth_sample_radius) if in_frame else None
            if in_frame and image_depth is not None and image_depth > 0 and oz <= image_depth + depth_tolerance_m:
                object_u = int(round(ou))
                object_v = int(round(ov))

    for frame_id in range(start_frame + 1, end_frame):
        target_world_position = observation_states[frame_id][:3]
        metric_distance = float(
            np.linalg.norm(target_world_position - current_world_position)
        )
        u, v, z, x, y = project_world_point(
            current_T_world_camera,
            current_T_world_base,
            target_world_position,
            intrinsic,
        )
        if u is None:
            candidates.append(Candidate(frame_id, None, None, metric_distance, None, False, False, (round(x, 6), round(y, 6))))
            continue

        in_frame = 0 <= u < w and 0 <= v < h
        image_depth = sample_depth(depth_m, u, v, depth_sample_radius) if in_frame else None
        visible = bool(in_frame and image_depth is not None and image_depth > 0 and z <= image_depth + depth_tolerance_m)
        candidates.append(Candidate(frame_id, (u, v), z, metric_distance, image_depth, in_frame, visible, (round(x, 6), round(y, 6))))

    final_point = (round(final_point_x, 6), round(final_point_y, 6))
    return candidates, final_point, (object_u, object_v)


def choose_three_visible(candidates: Iterable[Candidate]) -> tuple[Candidate | None, Candidate | None, Candidate | None]:
    def calculate_distance(point_a, point_b):
        """计算两点之间的欧氏距离"""
        return np.linalg.norm(np.array(point_a) - np.array(point_b))
    
    visible = [candidate for candidate in candidates if candidate.visible]
    if not visible:
        return None, None, None
    elif len(visible) < 2:
        return [visible[0], visible[0], visible[0]]
    visible.sort(key=lambda item: item.frame_id)
    
    min_candidate = visible[0]
    max_candidate = visible[-1]

    # 第一步：计算每段线段的长度
    segment_lengths = []
    for i in range(len(visible) - 1):
        dist = calculate_distance(visible[i].pixel, visible[i + 1].pixel)
        segment_lengths.append(dist)
    
    # 第二步：计算总长度
    total_length = sum(segment_lengths)
    half_length = total_length / 2.0
    
    # 第三步：找到中点所在的线段
    accumulated_distance = 0.0
    for i, seg_len in enumerate(segment_lengths):
        if accumulated_distance + seg_len >= half_length:
            return max_candidate, min_candidate, visible[i]
        accumulated_distance += seg_len

    # # fallback
    pixels = np.array([c.pixel for c in visible])
    center = np.mean(pixels, axis=0)
    distances = np.linalg.norm(center - pixels, axis=1)
    mid_index = np.argmin(distances)
    mid_candidate = visible[mid_index]
    
    return max_candidate, min_candidate, mid_candidate

def choose_farthest_visible(candidates: Iterable[Candidate]) -> Candidate | None:
    visible = [candidate for candidate in candidates if candidate.visible]
    if not visible:
        return None
    return max(visible, key=lambda item: item.frame_id)


def project_frame(
    camera_poses: list[np.ndarray],
    observation_states: list[np.ndarray],
    start_frame: int,
    target_frame: int,
    depth_m: np.ndarray | None,
    intrinsic: np.ndarray,
    image_width: int,
    image_height: int,
    depth_tolerance_m: float,
    depth_sample_radius: int = 0,
) -> Candidate:
    """把指定的未来帧投影到 start_frame 的相机里。

    build_candidates 只覆盖 start_frame+1 .. start_frame+max_horizon，而共享帧号
    （尤其是 fallback 的 +N 步）不保证落在那个区间里，所以这里单独算一遍，不依赖
    候选列表。depth_m 为 None（该相机没有深度流）时不做可见性判定，visible 恒 False。
    """
    current_world_position = observation_states[start_frame][:3]
    target_world_position = observation_states[target_frame][:3]
    metric_distance = float(np.linalg.norm(target_world_position - current_world_position))
    u, v, z, x, y = project_world_point(
        camera_poses[start_frame],
        state_to_pose_matrix(observation_states[start_frame]),
        target_world_position,
        intrinsic,
    )
    local_goal = (round(x, 6), round(y, 6))
    if u is None:
        return Candidate(target_frame, None, None, metric_distance, None, False, False, local_goal)
    in_frame = 0 <= u < image_width and 0 <= v < image_height
    image_depth = sample_depth(depth_m, u, v, depth_sample_radius) if (in_frame and depth_m is not None) else None
    visible = bool(in_frame and image_depth is not None and image_depth > 0 and z <= image_depth + depth_tolerance_m)
    return Candidate(target_frame, (u, v), z, metric_distance, image_depth, in_frame, visible, local_goal)


def select_goal_frames(
    args: argparse.Namespace,
    source: EpisodeSource,
    episode: int,
    df: pd.DataFrame,
    frames: list[int],
    setting: str,
) -> dict[int, FrameSelection]:
    """在驱动相机（head）上跑一遍可见性筛选，给每个当前帧定下未来目标帧。

    正常路径：投影未来位置 → 用 depth 过滤遮挡 → choose_three_visible 取
    最远/最近/中点三个可见点。

    fallback：没有可见点时退化成「当前帧往后第 args.fallback_steps 步」，不足
    fallback_steps 帧就用 episode 的最后一帧顶上。这条路径不做遮挡校验，按**原因**
    标成 goal_source='fallback_no_fov' 或 'fallback_no_depth'，下游要筛可以按它筛：

      fallback_no_fov    一个候选点都没投进画面。机器人原地转身或静止时，未来位置
                         要么甩到侧后方、要么贴在脚底下，相机看不到。这是几何死角，
                         调 fallback_steps 救不回来（实测 N=20~300 命中率都在个位数）。
      fallback_no_depth  点在画面内，但采到的深度全是 0。真机 depth 是稀疏点阵，
                         有效像素只有 ~4%，候选点落进空洞是常态。这才是 fallback
                         最初想覆盖的情况。
    """
    camera_poses = [as_pose(value) for value in df[f"pose.{setting}"].tolist()]
    observation_states = [np.array(value) for value in df["observation.state"].tolist()]
    _, camera_intrinsic, image_height, image_width = source.load_camera_config(setting)
    intrinsic = get_intrinsic(image_width, image_height, camera_intrinsic)
    last_frame = len(observation_states) - 1

    selections: dict[int, FrameSelection] = {}
    for frame in frames:
        depth_m = depth_to_meters(source.read_image(episode, frame, setting, "depth"), args.depth_scale)
        candidates, _, _ = build_candidates(
            camera_poses,
            observation_states,
            frame,
            depth_m,
            intrinsic,
            args.max_horizon,
            args.depth_tolerance,
            None,
            args.depth_sample_radius,
        )
        selected, selected_nearest, selected_mid = choose_three_visible(candidates)
        visible_count = sum(1 for c in candidates if c.visible)
        in_frame_count = sum(1 for c in candidates if c.in_frame)
        depth_hit_count = sum(1 for c in candidates if c.image_depth is not None and c.image_depth > 0)

        if selected is not None:
            selections[frame] = FrameSelection(
                frame=frame,
                goal_frame_id=selected.frame_id,
                nearest_frame_id=selected_nearest.frame_id,
                mid_frame_id=selected_mid.frame_id,
                local_goal=selected.local_goal or (0.0, 0.0),
                source="visible",
                visible_count=visible_count,
                candidate_count=len(candidates),
                in_frame_count=in_frame_count,
                depth_hit_count=depth_hit_count,
            )
            continue

        # 没有可见点，分三种原因。注意 image_depth 只在 in_frame 为真时才采样，所以
        # depth_hit_count == 0 同时覆盖了「没点在画面内」和「点在画面内但深度无效」，
        # 必须先看 in_frame_count 才能把两者分开。深度有效但点被挡住属于真·不可见。
        if depth_hit_count == 0 and frame < last_frame:
            reason = "fallback_no_fov" if in_frame_count == 0 else "fallback_no_depth"
            goal_frame_id = min(frame + args.fallback_steps, last_frame)
            nearest_frame_id = min(frame + 1, goal_frame_id)
            mid_frame_id = (frame + goal_frame_id) // 2
            fallback = project_frame(
                camera_poses, observation_states, frame, goal_frame_id,
                depth_m, intrinsic, image_width, image_height, args.depth_tolerance,
                args.depth_sample_radius,
            )
            selections[frame] = FrameSelection(
                frame=frame,
                goal_frame_id=goal_frame_id,
                nearest_frame_id=nearest_frame_id,
                mid_frame_id=mid_frame_id,
                local_goal=fallback.local_goal or (0.0, 0.0),
                source=reason,
                visible_count=visible_count,
                candidate_count=len(candidates),
                in_frame_count=in_frame_count,
                depth_hit_count=depth_hit_count,
            )
            continue

        fallback_local = candidates[-1].local_goal if candidates else (0.0, 0.0)
        selections[frame] = FrameSelection(
            frame=frame,
            goal_frame_id=None,
            nearest_frame_id=None,
            mid_frame_id=None,
            local_goal=fallback_local or (0.0, 0.0),
            source="none",
            visible_count=visible_count,
            candidate_count=len(candidates),
            in_frame_count=in_frame_count,
            depth_hit_count=depth_hit_count,
        )
    return selections


def candidate_int_pixel(candidate: Candidate | None, width: int, height: int) -> list[int] | None:
    """Candidate → 整数像素；投不出来或（取整后）落在画面外返回 None。

    必须用**取整后**的值判界：Candidate.in_frame 判的是浮点坐标，v=719.6 满足
    v < 720 算画面内，round 之后却是 720，直接越界。22/682 帧栽在这个边界上。
    """
    if not (candidate and candidate.pixel and candidate.in_frame):
        return None
    u = int(round(candidate.pixel[0]))
    v = int(round(candidate.pixel[1]))
    if not (0 <= u < width and 0 <= v < height):
        return None
    return [u, v]


def raw_pixel_to_grid(pixel: tuple[float, float], width: int, height: int, grid_size: int = 8) -> list[int]:
    u, v = pixel
    grid_x = int(round(u / (width / (grid_size + 1))))
    grid_y = int(round(v / (height / (grid_size + 1))))
    return [int(np.clip(grid_x, 1, grid_size)), int(np.clip(grid_y, 1, grid_size))]


def draw_candidates(
    image: Image.Image,
    candidates: list[Candidate],
    selected: Candidate | None = None,
    existing_goal: tuple[int, int] | None = None,
    selected_mid: Candidate | None = None,
    selected_nearest: Candidate | None = None,
) -> Image.Image:
    out = image.convert("RGB").copy()
    draw = ImageDraw.Draw(out)
    for candidate in candidates:
        if candidate.pixel is None:
            continue
        u, v = candidate.pixel
        color = (50, 160, 255) if candidate.in_frame else (160, 160, 160)
        if candidate.visible:
            color = (30, 210, 80)
        r = 4
        draw.ellipse((u - r, v - r, u + r, v + r), outline=color, width=2)
        draw.text((u + 5, v + 5), str(candidate.frame_id), fill=color)
    if selected and selected.pixel:
        u, v = selected.pixel
        draw.ellipse((u - 10, v - 10, u + 10, v + 10), outline=(255, 0, 0), width=4)
        draw.text((u + 12, v - 12), "selected", fill=(255, 0, 0))
    if existing_goal and existing_goal[0] >= 0 and existing_goal[1] >= 0:
        u, v = existing_goal
        draw.rectangle((u - 8, v - 8, u + 8, v + 8), outline=(255, 220, 0), width=3)
        draw.text((u + 10, v + 10), "existing", fill=(255, 220, 0))
    if selected_mid and selected_mid.pixel:
        u, v = selected_mid.pixel
        draw.ellipse((u - 10, v - 10, u + 10, v + 10), outline=(255, 0, 0), width=4)
        draw.text((u + 12, v - 12), "mid", fill=(255, 0, 0))
    if selected_nearest and selected_nearest.pixel:
        u, v = selected_nearest.pixel
        draw.ellipse((u - 10, v - 10, u + 10, v + 10), outline=(255, 0, 0), width=4)
        draw.text((u + 12, v - 12), "nearest", fill=(255, 0, 0))
    return out


def draw_depth(depth_m: np.ndarray) -> Image.Image:
    clipped = np.clip(depth_m, 0.0, 5.0)
    norm = (255.0 * (1.0 - clipped / 5.0)).astype(np.uint8)
    return Image.fromarray(norm, mode="L").convert("RGB")


def draw_bev(observation_states: list[np.ndarray], start_frame: int, selected: Candidate | None, actions: list[str], size: int = 640) -> Image.Image:
    points = np.array([state[:2] for state in observation_states], dtype=np.float64)
    lo = points.min(axis=0)
    hi = points.max(axis=0)
    scale = (size - 80) / max(float((hi - lo).max()), 1e-6)
    xy = (points - lo) * scale + 40
    img = Image.new("RGB", (size, size), "white")
    draw = ImageDraw.Draw(img)
    i = 0
    for a, b in zip(xy[:-1], xy[1:]):
        draw.line((a[0], size - a[1], b[0], size - b[1]), fill=(40, 40, 40), width=2)
        draw.text((a[0] + 8, size - a[1]), actions[i], fill=(255, 0, 0))
        i += 1
    sx, sy = xy[start_frame]
    draw.ellipse((sx - 7, size - sy - 7, sx + 7, size - sy + 7), fill=(20, 120, 255))
    draw.text((sx + 8, size - sy), "start", fill=(20, 120, 255))
    if selected:
        gx, gy = xy[selected.frame_id]
        draw.ellipse((gx - 8, size - gy - 8, gx + 8, size - gy + 8), fill=(255, 0, 0))
        draw.text((gx + 8, size - gy), f"goal {selected.frame_id}", fill=(255, 0, 0))
    return img


def write_report(out_dir: Path, annotation: dict, generated_files: list[str]) -> None:
    lines = [
        "# Pixel Goal Pipeline Sample",
        "",
        "该目录由 `scripts/dataset_converters/pixel_goal_auto_pipeline.py` 生成，用于检查单帧自动标注过程。",
        "",
        "## Annotation",
        "",
        "```json",
        json.dumps(annotation, ensure_ascii=False, indent=2),
        "```",
        "",
        "## Visualizations",
        "",
    ]
    lines.extend([f"- `{name}`" for name in generated_files])
    (out_dir / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def process_episode_setting(
    args: argparse.Namespace,
    source: EpisodeSource,
    episode: int,
    df: pd.DataFrame,
    frames: list[int],
    setting: str,
    selections: dict[int, FrameSelection],
    has_depth: bool,
    goal_camera: str,
) -> None:
    """把共享的目标帧号投影到 setting 这一路相机，写出标注。

    selections 由 select_goal_frames 在驱动相机上算好：这里不再做任何「选哪一帧」
    的决策，只负责投影 + 落盘，所以 head / chassis 的 relative_goal_frame_id 必然相同。
    """
    pose_key = f"pose.{setting}"
    goal_key = f"goal.{setting}"
    object_goal_key = f"object_goal.{setting}"
    observation_state_key = "observation.state"
    local_point_goal_key = f"local_point_goal.{setting}"
    final_point_key = "final_point"
    action_key = "action"
    goal_type_key = "goal_type"
    rel_key = f"relative_goal_frame_id.{setting}"
    nearest_visible_key = f"relative_nearest_visible_frame_id.{setting}"
    pixel_traj_key = f"pixel_traj.{setting}"
    if args.write_parquet:
        if goal_key not in df.columns:
            df[goal_key] = [[-1, -1]] * len(df)
        if rel_key not in df.columns:
            df[rel_key] = [-1] * len(df)
        if local_point_goal_key not in df.columns:
            df[local_point_goal_key] = [[0.0, 0.0, -1]] * len(df)
        if final_point_key not in df.columns:
            df[final_point_key] = [[0.0, 0.0]] * len(df)
        if object_goal_key not in df.columns:
            df[object_goal_key] = [[-1, -1]] * len(df)
        if nearest_visible_key not in df.columns:
            df[nearest_visible_key] = [-1] * len(df)
        if pixel_traj_key not in df.columns:
            df[pixel_traj_key] = [[[-1, -1], [-1, -1], [-1, -1]]] * len(df)

    camera_poses = [as_pose(value) for value in df[pose_key].tolist()]
    observation_states = [np.array(value) for value in df[observation_state_key].tolist()]
    actions = [str(value) for value in df[action_key]]

    _, camera_intrinsic, image_height, image_width = source.load_camera_config(setting)

    intrinsic = get_intrinsic(image_width, image_height, camera_intrinsic)
    image_size = [image_width, image_height]

    episode_dir = args.scene_dir / f"data/chunk-{episode // 1000:03d}/episode_{episode:06d}"
    # frame_*/annotation.json、summary.json 是调试产物。批量就地跑的时候，108 个
    # scene × 上千帧会在原始数据里堆出十几万个小目录（CPFS 上还特别慢），所以
    # --scene-root 模式默认关掉，只写 parquet；单 scene 调试时仍然默认写。
    write_artifacts = bool(getattr(args, "frame_artifacts", True))
    if write_artifacts:
        episode_dir.mkdir(parents=True, exist_ok=True)
    episode_results: list[dict] = []

    is_object_goal = goal_type_key in df.columns and df[goal_type_key].iloc[0] == "object"
    object_pose_missing = 0  # goal_position_* 缺值（NaN）的帧数，汇总进报告
    for frame in frames:
        # 跟随相机（如 chest）可能没有深度流：投影和落盘都不需要它，只有可视化的
        # 深度图和 local_goal 的采样深度会降级。
        depth_m = (
            depth_to_meters(source.read_image(episode, frame, setting, "depth"), args.depth_scale)
            if has_depth
            else None
        )
        object_pose = None
        if is_object_goal:
            # 显式判空。goal_position_* 是 float64 列，缺值读出来是 NaN 而不是 None，
            # 直接拿去投影不会报错：NaN 一路传到 `0 <= u < w` 的比较上恒为 False，
            # object_goal 静默写成 [-1,-1]——「数据本来就没有」和「物体不在画面里」
            # 被混成同一个结果，查都查不出来。实测 ObjectNav 的 63 个 parquet
            # 16771/16771 行的 goal_position 全是 NaN，走的就是这条静默路径。
            # 另：万一这列的 dtype 退化成 object（混进真 None 或字符串），
            # np.array([...]) 会得到 object 数组，矩阵乘法直接 TypeError 让整个
            # episode 失败，这里一并挡掉。
            raw_pose = np.array(
                [df["goal_position_x"].iloc[frame], df["goal_position_y"].iloc[frame], df["goal_position_z"].iloc[frame]],
                dtype=np.float64,
                # 注：object 列转 float64 会抛 ValueError/TypeError，交给上层按 scene 记失败
            )
            if np.all(np.isfinite(raw_pose)):
                object_pose = raw_pose
            else:
                object_pose_missing += 1

        candidates, final_point, object_goal = build_candidates(
            camera_poses,
            observation_states,
            frame,
            depth_m if depth_m is not None else np.zeros((image_height, image_width), dtype=np.float32),
            intrinsic,
            args.max_horizon,
            args.depth_tolerance,
            object_pose,
            args.depth_sample_radius,
        )
        # 选帧的决策全部来自驱动相机，这里只做投影。
        selection = selections[frame]
        project = lambda target: project_frame(  # noqa: E731
            camera_poses, observation_states, frame, target, depth_m,
            intrinsic, image_width, image_height, args.depth_tolerance,
            args.depth_sample_radius,
        )
        selected = project(selection.goal_frame_id) if selection.goal_frame_id is not None else None
        selected_nearest = project(selection.nearest_frame_id) if selection.nearest_frame_id is not None else None
        selected_mid = project(selection.mid_frame_id) if selection.mid_frame_id is not None else None
        local_goal = selection.local_goal if selected is not None else (
            candidates[-1].local_goal if candidates else (0.0, 0.0)
        )

        existing_goal = tuple(int(x) for x in df[goal_key].iloc[frame]) if goal_key in df else None

        frame_dir = episode_dir / f"frame_{frame:06d}"
        if args.save_images:
            rgb = source.read_image(episode, frame, setting, "rgb").convert("RGB")
            frame_dir.mkdir(parents=True, exist_ok=True)
            depth_vis = draw_depth(depth_m) if depth_m is not None else Image.new("RGB", (image_width, image_height))
            files = {
                f"00_current_rgb.{setting}.jpg": rgb,
                f"01_current_depth.{setting}.jpg": depth_vis,
                f"02_bev_trajectory.{setting}.jpg": draw_bev(observation_states, frame, selected, actions),
                f"03_projected_candidates.{setting}.jpg": draw_candidates(rgb, candidates),
                f"04_visible_and_selected.{setting}.jpg": draw_candidates(rgb, candidates, selected, existing_goal, selected_mid, selected_nearest),
            }
            generated = []
            for name, image in files.items():
                image.save(frame_dir / name)
                generated.append(name)
        elif write_artifacts:
            frame_dir.mkdir(parents=True, exist_ok=True)
            generated = []
        else:
            generated = []

        # pixel goal 只取决于目标点自己投得出来没有；nearest / mid 投不出来（离相机太近、
        # 跑到光心后面）不该连累 goal 被判废，它们只影响 pixel_traj 那三个点。
        #
        # 必须额外要求 in_frame：原来的 selected 来自 choose_three_visible，而 visible
        # 的定义里就含 in_frame，所以画面外的点天然进不来。改成「驱动相机选帧 + 跟随
        # 相机投影」之后这个隐含保证没了 —— 跟随相机（chassis）的视野和驱动相机
        # （head）不同，fallback 的 +N 步也不做可见性判定，于是会投出 (-3993, 1170)
        # 这种画面外的坐标。这种值对下游没有意义（模型只能输出画面内的像素），
        # 必须退回 [-1, -1] 哨兵。
        goal_pixel = candidate_int_pixel(selected, image_width, image_height)
        if goal_pixel is not None:
            raw_goal = goal_pixel
            grid_goal = raw_pixel_to_grid(selected.pixel, image_width, image_height)
            rel_goal = selected.frame_id - frame
            local_goal_image_depth = sample_depth(depth_m, raw_goal[0], raw_goal[1], args.depth_sample_radius) if depth_m is not None else -1.0
            # QC compatibility: a depth hole is unknown, never a numeric depth.
            if local_goal_image_depth is None or not np.isfinite(local_goal_image_depth) or local_goal_image_depth <= 0:
                local_goal_image_depth = -1.0
            local_goal = local_goal + (round(local_goal_image_depth, 6), )
            nearest_pixel = candidate_int_pixel(selected_nearest, image_width, image_height)
            nearest_frame_id = selected_nearest.frame_id - frame if nearest_pixel is not None else -1
            # pixel_traj 的每个点各自判界：画面外的点同样写哨兵，不要把越界坐标
            # 混进轨迹里。
            pixel_traj = [
                candidate_int_pixel(c, image_width, image_height) or [-1, -1]
                for c in (selected_nearest, selected_mid, selected)
            ]
        else:
            raw_goal = [-1, -1]
            grid_goal = [-1, -1]
            rel_goal = -1
            local_goal = local_goal + (-1, )
            nearest_frame_id = -1
            pixel_traj = [[-1, -1], [-1, -1], [-1, -1]]

        if args.write_parquet:
            df.at[frame, goal_key] = raw_goal
            df.at[frame, rel_key] = rel_goal
            df.at[frame, local_point_goal_key] = local_goal
            df.at[frame, final_point_key] = final_point
            df.at[frame, object_goal_key] = object_goal
            df.at[frame, nearest_visible_key] = nearest_frame_id
            df.at[frame, pixel_traj_key] = pixel_traj


        annotation = {
            "scene": source.scene_id,
            "episode": episode,
            "frame": frame,
            "setting": setting,
            "image_size": image_size,
            "generated_goal_raw_pixel": raw_goal,
            "generated_goal_grid_8x8": grid_goal,
            "generated_relative_goal_frame_id": rel_goal,
            "existing_goal_raw_pixel": list(existing_goal) if existing_goal else None,
            "existing_relative_goal_frame_id": int(df[rel_key].iloc[frame]) if rel_key in df else None,
            "visible_candidate_count": sum(1 for candidate in candidates if candidate.visible),
            "candidate_count": len(candidates),
            "local_goal": local_goal,
            "final_point": final_point,
            # 下面几项来自驱动相机的选帧结果，同一帧的所有相机取值相同，方便核对两路
            # pixel goal 是不是真的指向同一个物理点。
            "goal_camera": goal_camera,
            "goal_source": selection.source,
            "goal_frame_id": selection.goal_frame_id,
            "goal_camera_visible_count": selection.visible_count,
            "goal_camera_in_frame_count": selection.in_frame_count,
            "goal_camera_depth_hit_count": selection.depth_hit_count,
            "goal_pixel_in_frame": goal_pixel is not None,
            "object_pose_available": bool(is_object_goal and object_pose is not None),
            # 标注口径：换了采样半径的数据不能和旧数据混用，所以逐帧记下来。
            "depth_sample_radius": args.depth_sample_radius,
            "depth_tolerance": args.depth_tolerance,
            "fallback_steps": args.fallback_steps,
        }

        if write_artifacts:
            annotation_path = frame_dir / f"annotation.{setting}.json"
            annotation_path.write_text(json.dumps(annotation, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            generated.append(annotation_path.name)
        episode_results.append(annotation)

        if args.save_images:
            write_report(frame_dir, annotation, generated)


    summary = {
        "scene": source.scene_id,
        "episode": episode,
        "setting": setting,
        "goal_camera": goal_camera,
        "depth_sample_radius": args.depth_sample_radius,
        "frames_processed": len(episode_results),
        "frames": episode_results,
    }
    if write_artifacts:
        summary_path = episode_dir / f"summary.{setting}.json"
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.write_parquet:
        assert args.scene_dir is not None
        write_parquet_episode(args.scene_dir, episode, df)
        print(f"Updated parquet for episode {episode}: {args.scene_dir / f'data/chunk-{episode // 1000:03d}' / f'episode_{episode:06d}.parquet'}")

    if object_pose_missing:
        print(f"  [warn] {setting}: {object_pose_missing}/{len(frames)} 帧的 goal_position_* 为空，"
              f"这些帧的 object_goal 记 [-1,-1]")
    # 给批量模式汇总用的计数（不含逐帧明细，避免跨进程传一大坨 json）。
    usable = [
        a for a in episode_results
        if a["generated_goal_raw_pixel"] != [-1, -1] and a["goal_pixel_in_frame"]
    ]
    return {
        "setting": setting,
        "frames": len(episode_results),
        "object_pose_missing": object_pose_missing,
        "usable": len(usable),
        "usable_visible": sum(1 for a in usable if a["goal_source"] == "visible"),
        # usable_fallback 保持两类之和，老报告的口径不变；想按原因筛看下面两项。
        "usable_fallback": sum(1 for a in usable if a["goal_source"].startswith("fallback")),
        "usable_fallback_no_fov": sum(1 for a in usable if a["goal_source"] == "fallback_no_fov"),
        "usable_fallback_no_depth": sum(1 for a in usable if a["goal_source"] == "fallback_no_depth"),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--scene-dir", type=Path, help="Unpacked LeRobot scene directory.")
    src.add_argument("--tar-scene", type=Path, help="Packed LeRobot scene .tar.gz.")
    src.add_argument(
        "--scene-root",
        type=Path,
        help="批量模式：递归处理该目录下所有 scene（含 meta/episodes.jsonl 的目录）。"
             "标注**就地**写回每个 scene 自己的 parquet，不做副本。",
    )
    parser.add_argument(
        "--scene-workers",
        type=int,
        default=8,
        help="批量模式的并行进程数（默认 8）。并行单位是 scene；每个 worker 的 BLAS "
             "线程已被钉成 1，调这个值即可。",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=Path("./autolabel_reports"),
        help="批量模式的报告输出目录（默认 ./autolabel_reports）。只放汇总 json 和失败清单，"
             "不往原始数据目录里写。",
    )
    parser.add_argument(
        "--frame-artifacts",
        dest="frame_artifacts",
        action="store_true",
        default=None,
        help="写出 frame_*/annotation.<cam>.json 和 summary.<cam>.json。单 scene 模式默认开，"
             "批量模式默认关（108 个 scene 会在原始数据里堆出十几万个小目录）。",
    )
    parser.add_argument(
        "--no-frame-artifacts",
        dest="frame_artifacts",
        action="store_false",
        help="关闭逐帧调试产物，只写 parquet。",
    )
    parser.add_argument(
        "--frame",
        type=int,
        nargs="+",
        default=None,
        help="Frame index(es) to process. If omitted, process all frames in each episode.",
    )
    parser.add_argument("--scene-id", help="Scene id inside tar; defaults to tar basename.")
    parser.add_argument(
        "--goal-camera",
        default="head",
        help="驱动相机的名字子串（默认 head）。用它的 depth 做可见性筛选，选出 pixel goal "
             "对应的未来帧；其余相机复用这个帧号。",
    )
    parser.add_argument(
        "--project-cameras",
        type=lambda s: [item for item in s.split(",") if item],
        default=["chassis"],
        help="跟随相机的名字子串，逗号分隔（默认 chassis）。这些相机不自己选帧，直接把 "
             "--goal-camera 选出的那一帧投影到自己的像素系。未列出的相机（没有内参的 "
             "camera_frame*、没有深度的 chest 等）会被跳过而不是让 episode 失败。",
    )
    parser.add_argument(
        "--fallback-steps",
        type=int,
        default=40,
        help="所有候选点的深度都采不到有效值时，退化成「当前帧往后第 N 步」作为 pixel goal "
             "（默认 40）；剩余帧数不足就用 episode 最后一帧。",
    )
    parser.add_argument("--depth-scale", type=float, default=1000.0)
    parser.add_argument(
        "--depth-sample-radius",
        type=int,
        default=0,
        help="可见性判据取深度时的窗口半径（像素）：0=单点最近邻（默认，保持历史行为），"
             "r>0 取 (2r+1)^2 窗口内有效像素的中位数。真机 depth 是稀疏点阵，单点取值"
             "90%% 以上落进空洞；实测 r=4（9x9）能把「能选出目标」的帧从 65%% 提到 97%%，"
             "目标距离中位数 3.37m→4.08m。注意换值会改变标注分布，同一批数据必须统一口径。",
    )
    parser.add_argument("--depth-tolerance", type=float, default=0.25)
    parser.add_argument("--max-horizon", type=int, default=100)
    parser.add_argument("--output-dir", type=Path, help="Output directory for plotted image files.")
    parser.add_argument(
        "--save-images",
        action="store_true",
        help="Save visualization images for each processed frame.",
    )
    parser.add_argument(
        "--write-parquet",
        action="store_true",
        help="Write the computed goal and relative goal back into the source parquet file (requires --scene-dir).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Number of worker threads to use for episode processing.",
    )
    args = parser.parse_args()
    # frame_artifacts 的默认值跟模式走：单 scene 调试默认写，批量默认不写。
    if args.frame_artifacts is None:
        args.frame_artifacts = args.scene_root is None
    return args


def read_episodes_from_source(scene_dir: Path | None, tar_scene: Path | None, scene_id: str | None) -> list[dict]:
    if scene_dir is not None:
        return read_jsonl(os.path.join(scene_dir, "meta", "episodes.jsonl"))

    assert tar_scene is not None
    scene_id = scene_id or tar_scene.stem.replace(".tar", "")
    member_name = f"{scene_id}/meta/episodes.jsonl"
    with tarfile.open(tar_scene, "r:gz") as tar:
        member = tar.getmember(member_name)
        fileobj = tar.extractfile(member)
        if fileobj is None:
            raise FileNotFoundError(member_name)
        return [json.loads(line) for line in fileobj.read().decode("utf-8").splitlines() if line]


def remove_failed_episodes_from_jsonl(scene_dir: Path, failed_indices: set[int]) -> None:
    """【已停用】原来会把标注失败的 episode 从 meta/episodes.jsonl 里删掉。

    本脚本是**就地**跑在原始数据上的（--scene-root 指向 SHARE 下的导出目录），
    删 episodes.jsonl 等于改别人的原始数据，而且一旦某个 setting 抛异常就会连带
    删掉整条 episode，不可逆。改成只记录到 failed_scenes.txt，由人工决定怎么处理。
    函数体整体注释掉，保留签名是为了万一要回滚能直接对照。
    """
    print(
        f"[skip] 不从 {scene_dir / 'meta' / 'episodes.jsonl'} 删除失败 episode "
        f"{sorted(failed_indices)}（删除操作已停用，只记录）"
    )
    # jsonl_path = scene_dir / "meta" / "episodes.jsonl"
    # if not jsonl_path.exists() or not failed_indices:
    #     return
    # lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    # kept = []
    # for line in lines:
    #     if not line.strip():
    #         continue
    #     ep = json.loads(line)
    #     if ep.get("episode_index") not in failed_indices:
    #         kept.append(line)
    # jsonl_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    # print(f"Removed {len(failed_indices)} failed episode(s) from {jsonl_path}: {sorted(failed_indices)}")


def setup_parallel_logger(scene_dir: Path) -> logging.Logger:
    logger = logging.getLogger("parallel_info")
    logger.setLevel(logging.DEBUG)
    if not logger.handlers:
        log_path = scene_dir / "parallel_info.log"
        handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        logger.addHandler(handler)
    return logger


def find_scene_dirs(root: Path) -> list[Path]:
    """递归找出 root 下所有 scene 目录（判据：目录里有 meta/episodes.jsonl）。

    找到一个就不再往下钻，并且主动跳过 videos/data/qc 这三个大目录 —— 一个 scene
    下有上万张图，不剪枝的话光 walk 就要很久。
    """
    scenes: list[Path] = []
    for dirpath, dirnames, _ in os.walk(root):
        current = Path(dirpath)
        if (current / "meta" / "episodes.jsonl").exists():
            scenes.append(current)
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in ("videos", "data", "qc")]
    return sorted(scenes)


def process_one_scene(args: argparse.Namespace, scene_dir: Path) -> dict:
    """批量模式里单个 scene 的入口（跑在子进程里）。"""
    scene_args = _copy.copy(args)
    scene_args.scene_dir = scene_dir
    scene_args.tar_scene = None
    scene_args.scene_id = None

    episodes = read_episodes_from_source(scene_dir, None, None)
    episode_stats = []
    for episode in episodes:
        episode_stats.append(process_episode(scene_args, episode, scene_dir, None, None))

    frames = sum(e["frames"] for e in episode_stats)
    cam_keys = ("frames", "usable", "usable_visible", "usable_fallback",
                "usable_fallback_no_fov", "usable_fallback_no_depth", "object_pose_missing")
    cameras: dict[str, dict] = {}
    for e in episode_stats:
        for cam in e["cameras"]:
            acc = cameras.setdefault(cam["setting"], {k: 0 for k in cam_keys})
            for key in cam_keys:
                acc[key] += cam[key]
    return {
        "scene": scene_dir.name,
        "scene_dir": str(scene_dir),
        "episodes": len(episode_stats),
        "frames": frames,
        "visible": sum(e["visible"] for e in episode_stats),
        "fallback": sum(e["fallback"] for e in episode_stats),
        "fallback_no_fov": sum(e["fallback_no_fov"] for e in episode_stats),
        "fallback_no_depth": sum(e["fallback_no_depth"] for e in episode_stats),
        "none": sum(e["none"] for e in episode_stats),
        "cameras": cameras,
    }


def run_batch(args: argparse.Namespace) -> None:
    """--scene-root：按 scene 并行，就地写回各自的 parquet，最后出一份全局报告。"""
    root = args.scene_root.resolve()
    scenes = find_scene_dirs(root)
    if not scenes:
        raise ValueError(f"{root} 下没有找到任何含 meta/episodes.jsonl 的 scene 目录")
    if not (args.write_parquet or args.frame_artifacts):
        raise ValueError(
            "批量模式下既没有 --write-parquet 也没有 --frame-artifacts，跑完不会留下任何标注。"
            "就地写回原始 parquet 请加 --write-parquet。"
        )

    report_dir = args.report_dir.resolve()
    report_dir.mkdir(parents=True, exist_ok=True)
    print(f"根目录 : {root}")
    print(f"scene数: {len(scenes)}")
    print(f"写回   : {'原始 parquet（就地覆盖）' if args.write_parquet else '仅调试产物'}")
    print(f"报告   : {report_dir}")
    print(f"并行   : {args.scene_workers} 进程")
    print(f"深度采样: radius={args.depth_sample_radius} "
          f"({'单点最近邻' if args.depth_sample_radius <= 0 else f'{2*args.depth_sample_radius+1}x{2*args.depth_sample_radius+1} 窗口中位数'})")

    results: list[dict] = []
    failures: list[dict] = []
    # 进程池而不是线程池：并行单位是 scene（这批数据每个 scene 只有 1 个 episode，
    # 用原来的 --workers 线程池并行度恒为 1），而且绕开 GIL —— 逐候选投影那段是
    # 纯 Python，线程池对它无效。
    with ProcessPoolExecutor(max_workers=args.scene_workers) as executor:
        futures = {executor.submit(process_one_scene, args, scene): scene for scene in scenes}
        for done, future in enumerate(as_completed(futures), 1):
            scene = futures[future]
            try:
                record = future.result()
                results.append(record)
                usable = sum(c["usable"] for c in record["cameras"].values())
                total = sum(c["frames"] for c in record["cameras"].values()) or 1
                print(f"[{done}/{len(scenes)}] OK   {scene.name}  frames={record['frames']} 可用标注={usable}/{total} ({usable/total:.0%})")
            except Exception as exc:
                failures.append({"scene": scene.name, "scene_dir": str(scene), "error": f"{type(exc).__name__}: {exc}",
                                 "traceback": traceback.format_exc()})
                print(f"[{done}/{len(scenes)}] FAIL {scene.name}: {type(exc).__name__}: {exc}")

    results.sort(key=lambda r: r["scene"])
    report_path = report_dir / "autolabel_report.json"
    report_path.write_text(json.dumps({
        "root": str(root),
        "params": {
            "goal_camera": args.goal_camera,
            "project_cameras": args.project_cameras,
            "depth_sample_radius": args.depth_sample_radius,
            "depth_tolerance": args.depth_tolerance,
            "fallback_steps": args.fallback_steps,
            "max_horizon": args.max_horizon,
        },
        "scenes": results,
        "failures": failures,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if failures:
        (report_dir / "failed_scenes.txt").write_text(
            "\n".join(f"{f['scene']}\t{f['error']}" for f in failures) + "\n", encoding="utf-8")

    print("\n" + "=" * 112)
    print(f"{'scene':56s} {'frames':>7s} {'visible':>8s} {'no_fov':>8s} {'no_depth':>9s} {'none':>6s} {'可用率':>7s}")
    print("-" * 112)
    for r in results:
        total = sum(c["frames"] for c in r["cameras"].values()) or 1
        usable = sum(c["usable"] for c in r["cameras"].values())
        # scene 名前缀都一样，区分度全在尾巴（..._s0001_internnav_v2），所以截尾不截头。
        name = r["scene"] if len(r["scene"]) <= 56 else "…" + r["scene"][-55:]
        print(f"{name:56s} {r['frames']:7d} {r['visible']:8d} {r['fallback_no_fov']:8d} "
              f"{r['fallback_no_depth']:9d} {r['none']:6d} {usable/total:6.0%}")
    print("-" * 112)
    tf = sum(r["frames"] for r in results)
    tv = sum(r["visible"] for r in results)
    t_fov = sum(r["fallback_no_fov"] for r in results)
    t_dep = sum(r["fallback_no_depth"] for r in results)
    tn = sum(r["none"] for r in results)
    print(f"{'合计':56s} {tf:7d} {tv:8d} {t_fov:8d} {t_dep:9d} {tn:6d}")
    print(f"\n成功 {len(results)} / 失败 {len(failures)} 个 scene；报告写入 {report_path}")
    if failures:
        print(f"失败清单: {report_dir / 'failed_scenes.txt'}")


def main() -> None:
    args = parse_args()
    if args.scene_root:
        run_batch(args)
        return
    if args.write_parquet and args.tar_scene:
        raise ValueError("--write-parquet requires --scene-dir; cannot update parquet inside a tar archive")

    episodes = read_episodes_from_source(args.scene_dir, args.tar_scene, args.scene_id)
    logger = setup_parallel_logger(args.scene_dir) if args.scene_dir else None

    failed_indices: set[int] = set()
    lock = threading.Lock()

    if args.workers > 1:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {
                executor.submit(process_episode, args, episode, args.scene_dir, args.tar_scene, args.scene_id): episode
                for episode in episodes
            }
            for future in as_completed(futures):
                episode = futures[future]
                ep_idx = episode["episode_index"]
                try:
                    future.result()
                except Exception as exc:
                    tb = traceback.format_exc()
                    msg = f"Episode {ep_idx} failed: {exc}\n{tb}"
                    print(msg)
                    if logger:
                        logger.error(msg)
                    with lock:
                        failed_indices.add(ep_idx)
    else:
        for episode in episodes:
            ep_idx = episode["episode_index"]
            try:
                process_episode(args, episode, args.scene_dir, args.tar_scene, args.scene_id)
            except Exception as exc:
                tb = traceback.format_exc()
                msg = f"Episode {ep_idx} failed: {exc}\n{tb}"
                print(msg)
                if logger:
                    logger.error(msg)
                failed_indices.add(ep_idx)

    if failed_indices and args.scene_dir:
        remove_failed_episodes_from_jsonl(args.scene_dir, failed_indices)

def process_episode(
    args: argparse.Namespace,
    episode: dict,
    scene_dir: Path | None,
    tar_scene: Path | None,
    scene_id: str | None,
) -> dict:
    episode_idx = episode["episode_index"]
    with EpisodeSource(scene_dir, tar_scene, scene_id) as source:
        df = source.read_parquet(episode_idx)
        if args.frame is None:
            frames = list(range(len(df)))
        else:
            frames = sorted(set(args.frame))
            for frame in frames:
                if frame >= len(df):
                    raise IndexError(f"frame {frame} exceeds episode length {len(df)}")

        settings = GetSettings(episode_idx, scene_dir, tar_scene, scene_id)
        goal_setting, follower_settings = split_camera_roles(
            settings, args.goal_camera, args.project_cameras
        )

        # 一次筛选，所有相机共用：先在驱动相机上定下每个当前帧对应的未来目标帧。
        selections = select_goal_frames(args, source, episode_idx, df, frames, goal_setting)
        sources = [s.source for s in selections.values()]
        print(
            f"[episode {episode_idx}] goal camera={goal_setting} "
            f"visible={sources.count('visible')} "
            f"fallback_no_fov={sources.count('fallback_no_fov')} "
            f"fallback_no_depth={sources.count('fallback_no_depth')} "
            f"none={sources.count('none')} / {len(sources)} frames"
        )

        per_camera = []
        for setting in [goal_setting, *follower_settings]:
            per_camera.append(
                process_episode_setting(
                    args,
                    source,
                    episode_idx,
                    df,
                    frames,
                    setting,
                    selections,
                    has_depth=setting_has_depth(source, episode_idx, setting),
                    goal_camera=goal_setting,
                )
            )

    return {
        "episode": episode_idx,
        "frames": len(sources),
        "goal_camera": goal_setting,
        "visible": sources.count("visible"),
        # fallback 是两类之和，保持老报告口径；按原因筛看 fallback_no_* 两项。
        "fallback": sources.count("fallback_no_fov") + sources.count("fallback_no_depth"),
        "fallback_no_fov": sources.count("fallback_no_fov"),
        "fallback_no_depth": sources.count("fallback_no_depth"),
        "none": sources.count("none"),
        "cameras": per_camera,
    }


if __name__ == "__main__":
    main()
