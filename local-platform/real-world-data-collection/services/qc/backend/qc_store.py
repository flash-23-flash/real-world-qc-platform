#!/usr/bin/env python3
"""Transactional quality-control sidecar for the local MCAP replay service.

The store deliberately lives outside the recording tree.  It contains only
QC reports, human segment annotations and immutable dataset-version manifests;
the source MCAP/episode files are never changed by this module.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import uuid

from objectnav_categories import normalize_category
from qc_rejection_reasons import normalize_rejection
from shared_tags import SHARED_TAG_SCHEMA, validate_shared_review

MAX_BODY_BYTES = 512 * 1024
SCHEMA_VERSION = "vln-qc/1"
SIMPLE_REVIEW_POLICY = "human-confirm-v2"
# Human acceptance may acknowledge quality findings, never unreadable/changing
# source data. These names come from qc_scan, not from client-supplied flags.
HARD_SOURCE_CHECKS = {"source_files", "mcap_boundary", "recording_closed", "mcap_summary",
                      "source_metadata_stable", "source_files_stable"}
REVIEW_TASK_TYPES = {"ObjectNav", "PointNav", "InstructionsFollow", "LocoManipulation"}
TASK_TYPES = REVIEW_TASK_TYPES | {"PersonFollowing", "InstructionFollow"}
LEGACY_OPTIONAL_TAGS = {"scene_type", "narrow_passage", "obstacle_count"}
SHARED_TASK_SLUG = {"PointNav": "pointnav", "ObjectNav": "objectnav",
                    "InstructionsFollow": "instructionsfollow", "InstructionFollow": "instructionsfollow",
                    "LocoManipulation": "loco-manipulation"}
QUALITY = {"pending", "normal", "flawed", "error"}
MARKERS = {"Nav_Start", "Nav_Stop", "Manu_Start", "Manu_Stop"}
MARKER_ORDER = ("Nav_Start", "Nav_Stop", "Manu_Start", "Manu_Stop")
LIGHTING = {"natural", "artificial", "mixed", "unknown"}
BRIGHTNESS = {"strong", "medium", "weak", "mixed_reflection", "unknown"}
ANNOTATION_TAG_SCHEMA_VERSION = 1


def _tag_field(key, label, group, input_type, options=(), **extra):
    return {"key": key, "label": label, "group": group, "input": input_type,
            "required": key not in LEGACY_OPTIONAL_TAGS, "options": [{"value": value, "label": caption} for value, caption in options],
            **extra}


# This server-owned contract also supplies the form metadata. Client profiles
# cannot replace the definitions or weaken confirmation validation.
OBSTACLE_GROUPS = {
    "地面低矮障碍物": [
        ("small_scattered", "细小散落物", "笔、钥匙、钉子、眼镜"),
        ("cables_flat", "线缆与扁平物", "地面电缆、插线板、鼠标垫"),
        ("shoes_soft", "鞋服与软质物", "鞋、拖鞋、垃圾袋、毛绒玩具"),
        ("low_block", "低矮块状物", "纸箱、瓶罐、宠物食盆、低矮盆栽"),
    ],
    "立体 / 异构障碍物": [
        ("thin_support", "细杆与支架", "三脚架、灯架、立式风扇、独立衣帽架"),
        ("fence_screen", "围栏与屏障", "金属围栏、隔离栏、屏风、婴儿围栏"),
        ("upright_block", "立式块状物", "灭火器、丙烷罐、立式吸尘器"),
        ("plants_irregular", "植株与不规则物", "大型盆栽、龟背竹、枝叶外伸的绿植"),
    ],
    "悬空障碍物": [
        ("hanging_light", "悬挂灯具", "吊灯、悬挂式灯罩"),
        ("hanging_fabric", "悬垂织物", "悬挂窗帘、垂落布料、悬挂衣物"),
        ("suspended_object", "悬吊物件", "从上方悬吊的吊篮椅、吊挂装饰物"),
        ("side_projection", "侧向悬挑物", "壁挂灯、向通道突出且底部悬空的壁挂物"),
    ],
    "家具": [
        ("tables", "桌台类", "餐桌、书桌、茶几、熨衣板"),
        ("seating", "椅凳沙发类", "椅子、凳子、沙发、落地支架式吊篮椅"),
        ("storage_furniture", "柜架收纳类", "衣柜、橱柜、书架、鞋架、收纳货架"),
        ("beds", "床榻卧具类", "床、双层床、床架、床垫"),
    ],
    "其他": [
        ("doors_structures", "门体与场地结构", "门、门框、独立楼梯"),
        ("large_appliance", "大型家电设备", "冰箱、洗衣机、洗碗机"),
        ("special_equipment", "专用设备与工具", "机械夹爪、专用测试装置"),
        ("other_identified", "其他已识别物体", "能够确认身份，但不属于以上类别的物体"),
    ],
}


ANNOTATION_TAG_SCHEMA = {"version": ANNOTATION_TAG_SCHEMA_VERSION, "fields": [
    _tag_field("trajectory_length", "轨迹长度", "coarse", "select",
               [("0-5m", "0–5m"), ("5-15m", "5–15m"), ("15-30m", "15–30m"),
                ("30m+", "30m 及以上"), ("15-30m+", "15m 及以上（历史分档）")]),
    _tag_field("trajectory_type", "轨迹类型", "coarse", "select",
               [(value, value) for value in ("L", "U", "I", "S", "complex", "degenerate")]),
    _tag_field("turning_level", "转弯程度", "coarse", "text"),
    _tag_field("narrow_passage", "是否为窄道", "coarse", "boolean",
               [(True, "是"), (False, "否")], hint="机器人左右与障碍物的间隔为 10cm"),
    _tag_field("obstacle_count", "障碍物数量", "coarse", "text"),
    _tag_field("scene_type", "场景类型", "coarse", "select",
               [("xuehua_7f", "雪花7F"), ("xuehua_9f", "雪花9F"), ("home", "家庭场景"), ("industrial_manufacturing", "工业制造场景")]),
    _tag_field("task_label", "任务类型", "coarse", "text"),
    _tag_field("robot_type", "机器人类型", "coarse", "select",
               [(r, r) for r in ("EX001", "EX002", "M20S")] + [("unknown", "未知"), ("not_applicable", "无本体")]),
    _tag_field("difficult_obstacles", "障碍物", "fine", "multiselect",
               [("none", "无"), ("glass_door", "玻璃门"), ("reflective_floor", "强反光的地板"),
                ("low_threshold", "低矮门槛（可通行）"), ("high_threshold", "高门槛（不可通行）"),
                ("carpet", "地毯"), ("other", "其他")] +
               [(value, label) for group in OBSTACLE_GROUPS.values() for value, label, _ in group],
               groups={name: [value for value, _, _ in group] for name, group in OBSTACLE_GROUPS.items()},
               examples={value: examples for group in OBSTACLE_GROUPS.values() for value, _, examples in group},
               exclusive_value="none", custom_value="other", custom_key="difficult_obstacles_other"),
    _tag_field("lighting", "光照", "fine", "select",
               [("natural", "自然光"), ("artificial", "灯光"), ("mixed", "混合")]),
    _tag_field("brightness", "亮度", "fine", "select",
               [("strong", "强（亮）"), ("medium", "中（正常）"), ("weak", "弱（暗）"),
                ("mixed_reflection", "存在镜面反射的混合亮度")]),
    _tag_field("cross_room", "是否跨房间", "fine", "boolean", [(True, "是"), (False, "否")]),
    _tag_field("occlusion", "视线是否遮挡（拿物体）", "fine", "boolean", [(True, "是"), (False, "否")]),
]}


def validate_annotation_tags(tags, *, required=True, shared=False):
    """Normalize the current tag form without inventing missing answers."""
    if not isinstance(tags, dict):
        raise ValueError("标签必须为对象")
    clean = {}
    for field in ANNOTATION_TAG_SCHEMA["fields"]:
        key, label, kind = field["key"], field["label"], field["input"]
        value = tags.get(key)
        needed = required and (not shared or key not in LEGACY_OPTIONAL_TAGS)
        missing = f"请填写必填标签「{label}」"
        if kind == "boolean":
            if value is None or value == "":
                if needed:
                    raise ValueError(missing)
                clean[key] = None
            elif type(value) is not bool:
                raise ValueError(f"标签「{label}」请选择是或否")
            else:
                clean[key] = value
        elif kind == "multiselect":
            if value is None:
                value = []
            if not isinstance(value, list) or len(value) > len(field["options"]):
                raise ValueError(f"标签「{label}」必须为选项列表")
            choices = {item["value"] for item in field["options"]}
            if any(not isinstance(item, str) or item not in choices for item in value):
                raise ValueError(f"标签「{label}」包含无效选项")
            if len(value) != len(set(value)):
                raise ValueError(f"标签「{label}」不能重复选择")
            if needed and not value:
                raise ValueError(missing)
            if field["exclusive_value"] in value and len(value) > 1:
                raise ValueError(f"标签「{label}」的“无”不能与其他选项同时选择")
            clean[key] = list(value)
            custom_key = field["custom_key"]
            if custom_key in tags or field["custom_value"] in value:
                custom = _text(tags.get(custom_key), "其他困难障碍物", 512)
                if required and field["custom_value"] in value and not custom:
                    raise ValueError("请填写必填标签「其他困难障碍物」")
                clean[custom_key] = custom
        else:
            if value is None:
                value = ""
            if not isinstance(value, str):
                raise ValueError(f"标签「{label}」必须为文字")
            value = _text(value, label, 512)
            if needed and not value:
                raise ValueError(missing)
            choices = {item["value"] for item in field["options"]}
            # Historical unknown lighting values remain editable in drafts,
            # but never count as completed required annotations.
            legacy_unknown = not required and key in {"lighting", "brightness"} and value == "unknown"
            if kind == "select" and value and value not in choices and not legacy_unknown:
                raise ValueError(f"标签「{label}」包含无效选项，请重新选择")
            clean[key] = value
    return clean


class QCConflict(Exception):
    def __init__(self, current):
        super().__init__("QC document changed elsewhere; reload before saving")
        self.current = current


def _text(value, name, limit=512, required=False):
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValueError(f"{name} must be text <= {limit} characters")
    value.encode("utf-8", errors="strict")
    value = value.strip()
    if required and not value:
        raise ValueError(f"{name} is required")
    return value


def _number(value, name, minimum=0.0):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(result) or result < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return result


def _world_coordinate(value):
    """Validate an optional computed ObjectNav point without trusting it.

    The converter recomputes this value from registered depth and recorded TF;
    accepting the small, typed shape here only lets a browser preserve a
    server-computed preview in a draft.  Unknown keys are discarded.
    """
    if value in (None, ""):
        return None
    if not isinstance(value, dict):
        raise ValueError("pixel_goal.world_coordinate must be an object")
    frame = _text(value.get("world_frame", value.get("coordinate_frame")),
                  "pixel_goal.world_coordinate.world_frame", 32, True)
    if frame != "odom":
        raise ValueError("pixel_goal.world_coordinate.world_frame must be odom")
    raw_xyz = value.get("world_xyz_m", value.get("xyz_m"))
    if not isinstance(raw_xyz, (list, tuple)) or len(raw_xyz) != 3:
        raise ValueError("pixel_goal.world_coordinate.world_xyz_m must have 3 values")
    xyz = []
    for index, item in enumerate(raw_xyz):
        if isinstance(item, bool):
            raise ValueError(f"pixel_goal.world_coordinate.world_xyz_m[{index}] must be a number")
        try:
            number = float(item)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"pixel_goal.world_coordinate.world_xyz_m[{index}] must be a number")
        if not math.isfinite(number):
            raise ValueError(f"pixel_goal.world_coordinate.world_xyz_m[{index}] must be finite")
        xyz.append(number)
    return {"world_frame": frame, "coordinate_unit": "meters",
            "world_xyz_m": xyz}


def _pixel_goal(value):
    """Validate optional ObjectNav image-point supervision without guessing it."""
    if value in (None, ""):
        return None
    if not isinstance(value, dict):
        raise ValueError("pixel_goal must be an object")
    camera = _text(value.get("camera"), "pixel_goal.camera", 160, True)
    x = _number(value.get("x"), "pixel_goal.x")
    y = _number(value.get("y"), "pixel_goal.y")
    if x is None or y is None:
        raise ValueError("pixel_goal.x and pixel_goal.y are required")
    source = value.get("source", "human")
    if source not in {"human", "ai"}:
        raise ValueError("pixel_goal.source must be human or ai")
    confidence = value.get("confidence")
    if confidence is not None:
        confidence = _number(confidence, "pixel_goal.confidence")
        if confidence > 1:
            raise ValueError("pixel_goal.confidence must be <= 1")
    timestamp_s = value.get("timestamp_s")
    if timestamp_s is not None:
        timestamp_s = _number(timestamp_s, "pixel_goal.timestamp_s")
    out = {"camera": camera, "x": int(round(x)), "y": int(round(y)), "source": source,
           "confidence": confidence, "timestamp_s": timestamp_s}
    for key in ("image_width", "image_height"):
        raw = value.get(key)
        if raw is not None:
            number = _number(raw, f"pixel_goal.{key}")
            out[key] = int(round(number))
    # Replay snapshots provide these identities so later conversion can audit
    # the exact sample behind a click.  They remain optional for older drafts.
    if value.get("sample_id") is not None:
        sample_id = value.get("sample_id")
        if isinstance(sample_id, bool) or not isinstance(sample_id, (str, int)):
            raise ValueError("pixel_goal.sample_id must be text or an integer")
        out["sample_id"] = _text(str(sample_id), "pixel_goal.sample_id", 256, True)
    for key in ("bag_timestamp_ns", "header_timestamp_ns"):
        raw = value.get(key)
        if raw is not None:
            number = _number(raw, f"pixel_goal.{key}")
            out[key] = int(round(number))
    if value.get("frame_id") is not None:
        out["frame_id"] = _text(value.get("frame_id"), "pixel_goal.frame_id", 160)
    if value.get("coordinate_space") is not None:
        out["coordinate_space"] = _text(value.get("coordinate_space"), "pixel_goal.coordinate_space", 64)
    validation = value.get("depth_validation")
    if validation is not None:
        if not isinstance(validation, dict) or validation.get("method") != "exact_source_pixel":
            raise ValueError("pixel_goal.depth_validation requires exact_source_pixel")
        depth = validation.get("depth_mm")
        if isinstance(depth, bool) or not isinstance(depth, int) or not 0 <= depth <= 65535:
            raise ValueError("pixel_goal.depth_validation.depth_mm must be uint16")
        expected = "valid" if depth > 0 else "missing"
        if validation.get("status") != expected:
            raise ValueError("pixel_goal.depth_validation status disagrees with depth_mm")
        out["depth_validation"] = {"status": expected, "depth_mm": depth, "method": "exact_source_pixel"}
        # This records the browser's observation only. Conversion still checks
        # the raw source frame; this flag must never create a world coordinate.
        if expected == "missing":
            return out
    world = _world_coordinate(value.get("world_coordinate"))
    if world is not None:
        out["world_coordinate"] = world
    return out


def _markers(value):
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("markers must be an object")
    out = {}
    for key, raw in value.items():
        if key not in MARKERS:
            raise ValueError(f"unsupported marker: {key}")
        out[key] = _number(raw, key)
    # Operation times are legacy optional annotations, not navigation gates.
    # Preserve them, including overlaps/earlier operations, without silently
    # deleting colleagues' annotations. Completion checks Nav_Start/Stop only.
    return out


def accepted_report_findings(report):
    """Validate a completed scan and return its original non-pass findings."""
    checks, manual = report.get("checks"), report.get("manual_checks", [])
    if (not isinstance(checks, list) or not checks or not isinstance(manual, list)
            or any(not isinstance(item, dict) for item in checks + manual)):
        raise ValueError("检查报告缺少有效检查项，请重新运行全量检查")
    for item in checks:
        name, status = item.get("name", "未命名检查"), item.get("status")
        if status not in {"pass", "needs_review", "warning", "fail"}:
            raise ValueError(f"检查项尚未有效完成：{name} ({status})，请重新运行全量检查")
        if name in HARD_SOURCE_CHECKS and status != "pass":
            raise ValueError(f"原始录包尚不可安全转换：{name}；{item.get('message', '')}")
    return [dict(item, finding_group=group) for group, items in
            (("automatic", checks), ("manual", manual)) for item in items if item.get("status") != "pass"]


def validate_segment(raw, index=0, *, tag_schema_version=None, require_tags=False):
    if not isinstance(raw, dict):
        raise ValueError(f"segments[{index}] must be an object")
    sid = _text(raw.get("id") or f"segment-{index + 1}", "segment id", 80, True)
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", sid):
        raise ValueError("segment id contains unsupported characters")
    task = raw.get("task_type", "PointNav")
    if not (task == "" and not require_tags) and task not in TASK_TYPES:
        raise ValueError("unsupported task_type")
    # The browser editor intentionally uses flat field names so that the form
    # remains easy to inspect. Normalize those names into the canonical nested
    # contract while accepting the canonical form for API clients.
    marker_input = raw.get("markers")
    if marker_input is None:
        marker_input = {k: raw.get(k.lower()) for k in MARKERS}
        marker_input.update({k: raw.get(k) for k in MARKERS if k in raw})
    markers = _markers(marker_input)
    tags = raw.get("tags") or {}
    if not tags:
        tags = {"narrow_passage": raw.get("narrow_passage", None if tag_schema_version else False),
                "cross_room": raw.get("cross_room", None if tag_schema_version else False),
                "room_types": ([raw.get("room_type")] if raw.get("room_type") else []),
                "dynamic_obstacles": raw.get("dynamic_obstacle_count"),
                "static_obstacles": raw.get("static_obstacle_count"),
                "lighting": raw.get("lighting", "unknown") or "unknown",
                "brightness": raw.get("brightness", "unknown") or "unknown"}
    if not isinstance(tags, dict):
        raise ValueError("tags must be an object")
    annotation_tags = (validate_annotation_tags(tags, required=require_tags, shared="shared_review" in raw)
                       if tag_schema_version == ANNOTATION_TAG_SCHEMA_VERSION else {})
    room_types = tags.get("room_types") or []
    if not isinstance(room_types, list) or any(not isinstance(x, str) or len(x) > 64 for x in room_types):
        raise ValueError("tags.room_types must be a list of text")
    lighting = tags.get("lighting", "unknown") or "unknown"
    brightness = tags.get("brightness", "unknown") or "unknown"
    if lighting not in LIGHTING or brightness not in BRIGHTNESS:
        raise ValueError("unsupported lighting or brightness")
    for key in ("dynamic_obstacles", "static_obstacles"):
        value = tags.get(key)
        if value is not None and (type(value) is not int or value < 0 or value > 100000):
            raise ValueError(f"tags.{key} must be a nonnegative integer")
    tags_out = {
        "narrow_passage": bool(tags.get("narrow_passage", False)),
        "room_types": room_types[:32],
        "cross_room": bool(tags.get("cross_room", False)),
        "dynamic_obstacles": tags.get("dynamic_obstacles"),
        "static_obstacles": tags.get("static_obstacles"),
        "lighting": lighting,
        "brightness": brightness,
    }
    tags_out.update(annotation_tags)
    person = raw.get("person") or {}
    if not person:
        person = {"target_id": raw.get("person_target_id"), "gender": raw.get("person_gender"), "upper_clothing": raw.get("person_upper"),
                  "lower_clothing": raw.get("person_lower")}
    if not isinstance(person, dict):
        raise ValueError("person must be an object")
    person_out = {k: _text(person.get(k), f"person.{k}", 128)
                  for k in ("target_id", "gender", "upper_clothing", "lower_clothing")}
    quality = raw.get("quality", "pending")
    if quality not in QUALITY:
        raise ValueError("unsupported quality")
    review = raw.get("review") or {}
    if not isinstance(review, dict):
        raise ValueError("review must be an object")
    canonical = {
        "id": sid,
        "task_type": task,
        "instruction": _text(raw.get("instruction"), "instruction", 16000),
        # Independent optional language annotation. Never infer manipulation
        # from navigation text, and preserve it across task-type switches.
        "manipulation_instruction": _text(raw.get("manipulation_instruction"), "manipulation_instruction", 16000),
        "pixel_goal": _pixel_goal(raw.get("pixel_goal")),
        **normalize_category(raw),
        "markers": markers,
        "object_visible": bool(raw.get("object_visible", raw.get("stop_object_visible", False))),
        "object_reachable": bool(raw.get("object_reachable", raw.get("stop_reachable", False))),
        "person": person_out,
        "tags": tags_out,
        "quality": quality,
        "review": {
            "path_optimal": review.get("path_optimal", not raw["non_optimal_path"]
                                       if isinstance(raw.get("non_optimal_path"), bool) else None),
            "collision": review.get("collision", raw.get("collision")),
            "pause": review.get("pause", raw.get("stalled")),
            "notes": _text(review.get("notes") or raw.get("quality_notes"), "review.notes", 4000),
        },
        "status": raw.get("status", "draft") if raw.get("status", "draft") in {"draft", "approved"} else "draft",
    }
    if "shared_review" in raw:
        start, stop = markers.get("Nav_Start"), markers.get("Nav_Stop")
        duration = stop - start if start is not None and stop is not None and stop > start else None
        shared = validate_shared_review(raw["shared_review"], required=require_tags, duration_s=duration)
        if require_tags:
            if shared.get("task_type") and shared["task_type"] != SHARED_TASK_SLUG.get(task):
                raise ValueError("共享任务类别与已复核的导航任务不一致")
            if shared.get("robot_type") and tags_out.get("robot_type") and shared["robot_type"] != tags_out["robot_type"]:
                raise ValueError("共享机器本体与任务段选定的机器不一致")
            if tags_out.get("task_label") and tags_out["task_label"] not in {task, SHARED_TASK_SLUG.get(task)}:
                raise ValueError("任务类型标签与导航任务不一致")
        canonical["shared_review"] = shared
    for key, value in canonical["review"].items():
        if key != "notes" and value is not None and not isinstance(value, bool):
            raise ValueError(f"review.{key} must be true, false or null")
    if task == "ObjectNav" and canonical["status"] == "approved" and not canonical["category"]:
        raise ValueError("ObjectNav 类别不能为空；请选择语义类别或填写其他类别，拿不准请保留草稿")
    # Flat aliases keep older/browser clients backward compatible.
    canonical.update({
        "object_category": canonical["category"],
        "person_target_id": person_out["target_id"], "person_gender": person_out["gender"], "person_upper": person_out["upper_clothing"],
        "person_lower": person_out["lower_clothing"],
        "nav_start": markers.get("Nav_Start"), "nav_stop": markers.get("Nav_Stop"),
        "manu_start": markers.get("Manu_Start"), "manu_stop": markers.get("Manu_Stop"),
        "stop_object_visible": canonical["object_visible"], "stop_reachable": canonical["object_reachable"],
        "narrow_passage": tags_out["narrow_passage"], "cross_room": tags_out["cross_room"],
        "room_type": tags_out["room_types"][0] if tags_out["room_types"] else "",
        "dynamic_obstacle_count": tags_out["dynamic_obstacles"], "static_obstacle_count": tags_out["static_obstacles"],
        "lighting": tags_out["lighting"], "brightness": tags_out["brightness"],
        "collision": canonical["review"]["collision"], "stalled": canonical["review"]["pause"],
        "non_optimal_path": not canonical["review"]["path_optimal"]
        if isinstance(canonical["review"]["path_optimal"], bool) else None,
        "quality_notes": canonical["review"]["notes"],
    })
    return canonical


def shared_export_hold(document):
    """A human review can finish before its task/quality is admitted to training."""
    for i, segment in enumerate(document.get("segments", []), 1):
        if "shared_review" not in segment:
            continue
        shared = segment["shared_review"]
        prefix = f"任务段 {i}："
        if shared.get("data_quality") == "discard":
            return prefix + "已标记丢弃，保留质检记录，不进入训练集"
        if shared.get("data_quality") not in {"normal", "flawed"}:
            return prefix + "数据质量待核实，暂缓训练集转换"
        if shared.get("training_admission") == "hold":
            return prefix + "按训练准入记录暂缓转换"
        if shared["data_quality"] == "flawed" and (shared.get("training_admission") != "admitted" or
                not (shared.get("training_admission_evidence") or "").strip()):
            return prefix + "瑕疵样本待确认训练准入规则"
        if segment.get("task_type") not in {"PointNav", "ObjectNav"}:
            return prefix + "任务类型已记录，等待对应的 Episode 转换器"
    return ""


def validate_document(body):
    if not isinstance(body, dict):
        raise ValueError("QC document must be an object")
    expected = body.get("expected_version", 0)
    if type(expected) is not int or expected < 0:
        raise ValueError("expected_version must be a nonnegative integer")
    segments = body.get("segments") or []
    if not isinstance(segments, list) or len(segments) > 1000:
        raise ValueError("segments must be a list with at most 1000 items")
    tag_schema = body.get("tag_schema_version")
    if tag_schema is not None and (type(tag_schema) is not int or tag_schema != ANNOTATION_TAG_SCHEMA_VERSION):
        raise ValueError("标签版本已更新，请刷新页面后重新提交")
    seen = set()
    clean = []
    for i, row in enumerate(segments):
        try:
            segment = validate_segment(row, i, tag_schema_version=tag_schema,
                                       require_tags=body.get("status") == "approved")
        except ValueError as exc:
            raise ValueError(f"任务段 {i + 1}：{exc}") from exc
        if segment["id"] in seen:
            raise ValueError("duplicate segment id")
        seen.add(segment["id"])
        clean.append(segment)
    if body.get("status") == "approved" and any(
            segment["task_type"] == "ObjectNav" and not segment["category"] for segment in clean):
        raise ValueError("ObjectNav 类别不能为空；请选择语义类别或填写其他类别，拿不准请保留草稿")
    tags = body.get("global_tags") or {}
    if not isinstance(tags, dict):
        raise ValueError("global_tags must be an object")
    clean = {
        "expected_version": expected,
        "operator": _text(body.get("operator"), "operator", 128),
        "notes": _text(body.get("notes"), "notes", 8000),
        "global_tags": tags,
        "segments": clean,
        "status": body.get("status", "draft") if body.get("status", "draft") in {"draft", "approved", "rejected"} else "draft",
    }
    if tag_schema is not None:
        clean["tag_schema_version"] = tag_schema
    if 'rejection_reasons' in body or 'rejection_note' in body:
        clean.update(normalize_rejection(body))
    return clean


class QCStore:
    def __init__(self, root: Path, dataset_root: Path, cache_root: Path, *, sources=None):
        self.root = Path(root).resolve()
        self.dataset_root = Path(dataset_root).resolve()
        self.cache_root = Path(cache_root).resolve()
        from recording_sources import RecordingSources
        self.sources = sources if sources is not None else RecordingSources(self.dataset_root)
        if self.sources.root != self.dataset_root:
            raise ValueError("QC source resolver belongs to another dataset root")
        self.sources.require_separate(self.root)
        for protected in (self.dataset_root, self.cache_root):
            if self.root == protected or self.root.is_relative_to(protected) or protected.is_relative_to(self.root):
                raise ValueError("qc-root must be separate from recording root and cache")
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "qc.sqlite3"
        self.profile_path = self.root / "profile.json"
        with closing(self._connect()) as con, con:
            con.execute("PRAGMA journal_mode=DELETE")
            con.execute("PRAGMA synchronous=FULL")
            con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            old = con.execute("SELECT value FROM meta WHERE key='dataset_root'").fetchone()
            if old and old[0] != str(self.dataset_root):
                raise ValueError("QC store belongs to another dataset root")
            con.execute("INSERT OR IGNORE INTO meta VALUES ('dataset_root', ?)", (str(self.dataset_root),))
            con.execute("CREATE TABLE IF NOT EXISTS documents (session_id TEXT NOT NULL, version INTEGER NOT NULL, updated_at TEXT NOT NULL, body_json TEXT NOT NULL, PRIMARY KEY(session_id, version))")
            con.execute("CREATE TABLE IF NOT EXISTS reports (session_id TEXT PRIMARY KEY, report_json TEXT NOT NULL, updated_at TEXT NOT NULL)")
            con.execute("CREATE TABLE IF NOT EXISTS versions (version_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, manifest_json TEXT NOT NULL)")

    def profile(self):
        if not self.profile_path.is_file():
            return {"name": "vln-default", "required_topics": [], "expected_rates_hz": {},
                    "expected_resolution": {}, "scene_manifest": "", "calibration_manifest": "",
                    "annotation_tag_schema": deepcopy(ANNOTATION_TAG_SCHEMA), "shared_tag_schema": deepcopy(SHARED_TAG_SCHEMA)}
        try:
            value = json.loads(self.profile_path.read_text(encoding="utf-8"))
            value = value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            value = {}
        return {**value, "annotation_tag_schema": deepcopy(ANNOTATION_TAG_SCHEMA), "shared_tag_schema": deepcopy(SHARED_TAG_SCHEMA)}

    def save_profile(self, value):
        if not isinstance(value, dict):
            raise ValueError("profile must be an object")
        clean = dict(value)
        clean.pop("annotation_tag_schema", None)
        clean.pop("shared_tag_schema", None)
        clean["name"] = _text(clean.get("name", "vln-profile"), "profile.name", 128, True)
        required = clean.get("required_topics", [])
        if not isinstance(required, list) or len(required) > 1000 or any(not isinstance(x, str) or len(x) > 512 for x in required):
            raise ValueError("required_topics must be a list of text")
        clean["required_topics"] = required
        for key in ("expected_rates_hz", "expected_resolution"):
            if not isinstance(clean.get(key, {}), dict):
                raise ValueError(f"{key} must be an object")
        self.profile_path.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return clean

    def _connect(self):
        con = sqlite3.connect(str(self.path), timeout=15)
        con.execute("PRAGMA busy_timeout=15000")
        return con

    def _latest(self, con, sid):
        row = con.execute("SELECT body_json FROM documents WHERE session_id=? ORDER BY version DESC LIMIT 1", (sid,)).fetchone()
        return json.loads(row[0]) if row else None

    def document(self, sid, reference):
        with closing(self._connect()) as con:
            current = self._latest(con, sid)
        if current:
            return {"enabled": True, "raw_read_only": True, "reference": reference, "document": current, "version": current["version"]}
        empty = {"version": 0, "session_id": sid, "segments": [], "operator": "", "notes": "", "global_tags": {}, "status": "draft"}
        return {"enabled": True, "raw_read_only": True, "reference": reference, "document": empty, "version": 0}

    def history(self, sid):
        with closing(self._connect()) as con:
            return [json.loads(r[0]) for r in con.execute("SELECT body_json FROM documents WHERE session_id=? ORDER BY version DESC LIMIT 100", (sid,))]

    def save_document(self, sid, body, reference, *, reject_reviewer=None):
        clean = validate_document(body)
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            previous = self._latest(con, sid)
            current_version = previous["version"] if previous else 0
            if clean.pop("expected_version") != current_version:
                raise QCConflict(previous)
            previous_shared = {s["id"] for s in (previous or {}).get("segments", []) if "shared_review" in s}
            for segment in clean["segments"]:
                if segment["id"] in previous_shared and "shared_review" not in segment:
                    raise ValueError("共享标签已更新，请刷新后继续编辑")
                if reject_reviewer and "shared_review" in segment:
                    segment["shared_review_audit"] = {"reviewer": reject_reviewer, "reviewed_at": now,
                                                      "rule_version": SHARED_TAG_SCHEMA["adapter_version"]}
            if previous and previous.get("source_ref") != reference.get("source_ref"):
                raise ValueError("session source changed")
            if previous and previous.get("status") == "rejected" and clean["status"] != "rejected":
                # Saving a draft cannot silently undo an explicit rejection.
                clean["status"] = "rejected"
            if previous and 'rejection_reasons' not in clean:
                # Older clients saving a draft must not erase a recorded reason.
                clean.update({k: previous[k] for k in ('rejection_reasons', 'rejection_note') if k in previous})
            if clean['status'] == 'rejected' and (
                    not previous or previous.get('status') != 'rejected'
                    or previous.get('rejection_reasons')):
                clean.update(normalize_rejection(clean, required=True))
            record = dict(reference)
            record.update(clean)
            record.update({"session_id": sid, "version": current_version + 1, "updated_at": now, "schema_version": SCHEMA_VERSION})
            packed = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True)
            record["document_sha256"] = hashlib.sha256(packed.encode()).hexdigest()
            con.execute("INSERT INTO documents VALUES (?, ?, ?, ?)", (sid, record["version"], now, json.dumps(record, ensure_ascii=False, allow_nan=False)))
            return record

    def reject_review(self, sid, body, reference):
        """Reject a recording without requiring completed task/tag annotations."""
        if not isinstance(body, dict) or body.get("confirm") is not True:
            raise ValueError("请确认将此数据标记为质检不通过")
        expected = body.get("expected_version")
        if type(expected) is not int or expected < 0:
            raise ValueError("expected_version must be a nonnegative integer")
        reviewer = _text(body.get("reviewer"), "reviewer", 128).strip()
        if not reviewer:
            raise ValueError("请填写标注员姓名")
        reasons = normalize_rejection(body, required=True)
        current = self.document(sid, reference)["document"]
        if current["version"] != expected:
            raise QCConflict(current)
        submitted = body.get("document", current)
        if not isinstance(submitted, dict):
            raise ValueError("标注文档必须为 JSON 对象")
        record = self.save_document(sid, {**submitted, "expected_version": expected,
                                         "operator": reviewer, "status": "rejected", **reasons}, reference,
                                    reject_reviewer=reviewer)
        return {"document": record, "version": record["version"], "raw_read_only": True,
                "qc_completed": False, "qc_rejected": True}

    def report(self, sid):
        with closing(self._connect()) as con:
            row = con.execute("SELECT report_json FROM reports WHERE session_id=?", (sid,)).fetchone()
            return json.loads(row[0]) if row else None

    def save_report(self, sid, report):
        report = dict(report, report_revision=uuid.uuid4().hex,
                      updated_at=datetime.now(timezone.utc).isoformat())
        packed = json.dumps(report, ensure_ascii=False, allow_nan=False)
        with closing(self._connect()) as con, con:
            con.execute("INSERT OR REPLACE INTO reports VALUES (?, ?, ?)", (sid, packed, datetime.now(timezone.utc).isoformat()))
        return report

    def complete_review(self, sid, body, reference, validate_qualification):
        """Atomically record the reviewer's overall acceptance and task labels.

        Qualification is checked inside this transaction against the same
        document/report revisions that will be committed. No recording, task,
        interval or quality finding is fabricated by the confirmation button.
        """
        if not isinstance(body, dict) or body.get("confirm") is not True:
            raise ValueError("请确认已完成回放复核，再提交质检完成")
        reviewer = _text(body.get("reviewer"), "reviewer", 128)
        if not reviewer:
            raise ValueError("请选择质检人员并填写审核人")
        expected = body.get("expected_version")
        if type(expected) is not int or expected < 0:
            raise ValueError("缺少有效的标注文档版本，请刷新后重试")
        revision = body.get("report_revision")
        if not isinstance(revision, str) or not revision or len(revision) > 128:
            raise ValueError("缺少全量检查报告版本，请先运行检查或刷新报告")
        submitted = body.get("document")
        if not isinstance(submitted, dict):
            raise ValueError("请提交任务段标注文档")
        if type(submitted.get("tag_schema_version")) is not int or submitted["tag_schema_version"] != ANNOTATION_TAG_SCHEMA_VERSION:
            raise ValueError("标签版本已更新，请刷新页面填写全部必填标签后再确认")
        segments = submitted.get("segments")
        if not isinstance(segments, list) or not segments:
            raise ValueError("请至少添加一个实际导航任务段")
        prepared = []
        for index, segment in enumerate(segments):
            label = f"任务段 {index + 1}："
            if not isinstance(segment, dict):
                raise ValueError(label + "标注格式不正确")
            if segment.get("task_type") not in REVIEW_TASK_TYPES:
                raise ValueError(label + "请选择支持的导航任务")
            if not isinstance(segment.get("shared_review"), dict):
                raise ValueError(label + "请刷新页面并填写真机与仿真共享标签")
            # Overall acceptance is separate from optional detailed findings.
            # Never rewrite pending/flawed/error or unknown/negative flags into
            # invented 'normal', optimal, collision-free or reachable labels.
            prepared.append(dict(segment, status="approved"))
        clean = validate_document(dict(submitted, expected_version=expected, operator=reviewer,
                                       status="approved", segments=prepared))
        clean.pop("expected_version")
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            previous = self._latest(con, sid)
            current_version = previous["version"] if previous else 0
            row = con.execute("SELECT report_json FROM reports WHERE session_id=?", (sid,)).fetchone()
            report = json.loads(row[0]) if row else None
            if expected != current_version or (report and revision != report.get("report_revision")):
                raise QCConflict({"document": previous, "version": current_version, "report": report})
            if not report or report.get("mode") != "full":
                raise ValueError("请先完成全量检查，抽样检查不能用于最终质检")
            if not report.get("source_episode_sha256"):
                raise ValueError("旧检查报告未绑定录制元信息，请重新运行一次全量检查后再完成质检")
            if report["source_episode_sha256"] != reference.get("source_episode_sha256"):
                raise ValueError("录制元信息在检查后发生变化，请重新运行全量检查并核对标注")
            if report.get("overall_status") in {"running", "queued"} or report.get("status") in {"running", "queued"}:
                raise ValueError("全量检查正在排队或运行，请等待检查完成")
            if report.get("overall_status") not in {"needs_review", "pass", "fail", "warning"}:
                raise ValueError("检查报告尚未成功完成，请重新运行全量检查")
            findings = accepted_report_findings(report)
            if previous and any(previous.get(key) != reference.get(key)
                                for key in ("source_ref", "source_episode_sha256")):
                raise ValueError("原始录制已变化，请重新检查并核对标注")
            stamp = datetime.now(timezone.utc).isoformat()
            record = dict(reference, **clean)
            record.update(session_id=sid, version=current_version + 1, updated_at=stamp,
                          schema_version=SCHEMA_VERSION, review_policy=SIMPLE_REVIEW_POLICY,
                          acceptance={"confirmed": True, "reviewed_by": reviewer, "reviewed_at": stamp,
                                      "scan_report_revision": revision, "findings_preserved": True})
            for segment in record["segments"]:
                segment["shared_review_audit"] = {"reviewer": reviewer, "reviewed_at": stamp,
                                                  "rule_version": SHARED_TAG_SCHEMA["adapter_version"],
                                                  "scan_report_revision": revision}
            hashed = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True)
            record["document_sha256"] = hashlib.sha256(hashed.encode("utf-8")).hexdigest()
            automatic_status = ("fail" if any(x["status"] == "fail" for x in report["checks"])
                                else "needs_review" if any(x["status"] != "pass" for x in report["checks"]) else "pass")
            approved_report = dict(report, reviewed_by=reviewer, reviewed_at=stamp,
                                   review_policy=SIMPLE_REVIEW_POLICY, automatic_status=automatic_status,
                                   accepted_findings=findings,
                                   overall_status="pass", status="pass", updated_at=stamp,
                                   report_revision=uuid.uuid4().hex)
            validate_qualification(sid, reference, record, approved_report)
            con.execute("INSERT INTO documents VALUES (?,?,?,?)",
                        (sid, record["version"], stamp, json.dumps(record, ensure_ascii=False, allow_nan=False)))
            con.execute("UPDATE reports SET report_json=?,updated_at=? WHERE session_id=?",
                        (json.dumps(approved_report, ensure_ascii=False, allow_nan=False), stamp, sid))
        return {"document": record, "version": record["version"], "report": approved_report,
                "raw_read_only": True}

    def review_report(self, sid, body):
        if not isinstance(body, dict):
            raise ValueError("review must be an object")
        reviewer = _text(body.get("reviewer"), "reviewer", 128, True)
        approved = body.get("approved") is True
        # Read/approve/write as one transaction. Never restore an old pass over
        # a queued rescan, or approve a report replaced by another reviewer.
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT report_json FROM reports WHERE session_id=?", (sid,)).fetchone()
            if not row:
                raise ValueError("run a QC scan before reviewing the report")
            report = json.loads(row[0])
            if report.get("overall_status") in {"running", "queued"}:
                raise ValueError("QC scan is still queued/running; wait for its result")
            revision = report.get("report_revision")
            if revision and body.get("expected_revision") != revision:
                raise QCConflict(report)
            if any(item.get("status") == "fail" for item in report.get("checks", [])):
                raise ValueError("automatic QC has failing checks")
            report["reviewed_by"] = reviewer
            report["reviewed_at"] = datetime.now(timezone.utc).isoformat()
            report["manual_checks"] = [dict(item, status="pass" if approved else "needs_review")
                                        for item in report.get("manual_checks", [])]
            report["overall_status"] = "pass" if approved else "needs_review"
            report["status"] = report["overall_status"]
            report["report_revision"] = uuid.uuid4().hex
            report["updated_at"] = report["reviewed_at"]
            con.execute("UPDATE reports SET report_json=?,updated_at=? WHERE session_id=?",
                        (json.dumps(report, ensure_ascii=False, allow_nan=False), report["updated_at"], sid))
            return report

    def versions(self):
        with closing(self._connect()) as con:
            return [json.loads(r[0]) for r in con.execute("SELECT manifest_json FROM versions ORDER BY created_at DESC")]

    def version(self, version_id):
        if not isinstance(version_id, str) or not re.fullmatch(r"vln-[A-Za-z0-9T_-]+", version_id):
            raise ValueError("invalid version id")
        path = self.root / "versions" / version_id / "manifest.json"
        if not path.is_file():
            raise KeyError("unknown QC version")
        return json.loads(path.read_text(encoding="utf-8"))

    def publish(self, sid, reference, report, label=""):
        if not report or report.get("overall_status") != "pass" or report.get("mode") != "full":
            raise ValueError("full QC report must be automatically clean and manually approved before publishing")
        document = self.document(sid, reference).get("document")
        if not document or document.get("status") != "approved":
            raise ValueError("QC document must be approved before publishing")
        simple_review = (document.get("review_policy") == SIMPLE_REVIEW_POLICY
                         and report.get("review_policy") == SIMPLE_REVIEW_POLICY
                         and (document.get("acceptance") or {}).get("confirmed") is True)
        hold = shared_export_hold(document)
        if hold:
            raise ValueError(hold)
        if any((not simple_review and x.get("quality") == "pending") or x.get("status") != "approved"
               for x in document.get("segments", [])):
            raise ValueError("every segment must be approved and have a quality label")
        version_id = "vln-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        manifest = {"version_id": version_id, "label": _text(label, "label", 80), "schema_version": SCHEMA_VERSION, "created_at": datetime.now(timezone.utc).isoformat(), "session_id": sid, "source": reference, "report": report, "document": document}
        with closing(self._connect()) as con, con:
            con.execute("INSERT INTO versions VALUES (?, ?, ?)", (version_id, manifest["created_at"], json.dumps(manifest, ensure_ascii=False, allow_nan=False)))
        out = self.root / "versions" / version_id
        out.mkdir(parents=True, exist_ok=False)
        (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (out / "segments.jsonl").write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in document.get("segments", [])), encoding="utf-8")
        return manifest
