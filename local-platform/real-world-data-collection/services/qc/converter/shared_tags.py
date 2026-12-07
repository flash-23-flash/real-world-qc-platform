"""Real-episode adapter for the shared VLN dimensions.

The review record keeps original input and provenance.  Nested scene/event and
target dictionaries awaiting joint publication are explicitly versioned here.
This adapter does not change the simulation producer or rewrite stored episodes.
"""
import math
from copy import deepcopy


VERSION = "real-qc.shared.v1"
UNKNOWN = "unknown"
NA = "not_applicable"
DIMENSIONS = (
    "scene_asset", "task_type", "robot_type", "platform_source", "data_quality",
    "real_data_type", "static_obstacle", "dynamic_obstacle", "trajectory_type",
    "path_length_bucket", "turn_severity", "is_narrow_corridor", "3d_obstacle", "目标类型",
)
SCENE_TAXONOMY = {
    "居住生活场景": ["普通住宅", "住宅附属空间"],
    "城市户外场景": ["城市道路", "人行空间", "城市广场", "城市公园", "居住社区", "城市公共空间"],
    "工业制造场景": ["制造工厂", "仓储物流空间"],
    "商业零售场景": ["大型商场", "专业零售", "商业公共空间"],
    "教育文化场景": ["学校", "展览馆", "文化中心", "培训机构"],
    "办公商务场景": ["办公空间", "企业公共空间", "商务园区"],
    "医疗健康场景": ["综合医院", "养老机构"],
    "交通枢纽场景": ["机场", "火车站", "地铁站", "汽车客运站", "停车场", "交通连接空间", "城市交通设施"],
    "服务场景": ["生活服务"],
    "体育娱乐休闲场景": ["体育场馆", "健身空间", "游泳设施", "娱乐空间", "演出空间", "休闲空间"],
    "特殊及受限场景": ["实验室", "建筑施工", "能源/市政设施"],
}
TASK_TYPES = ["pointnav", "objectnav", "instructionsfollow", "loco-manipulation"]
SHARED_OPTIONS = {
    "task_type": TASK_TYPES,
    "robot_type": ["EX001", "EX002", "M20S", UNKNOWN, NA],
    "platform_source": ["teleop", "bodyless", UNKNOWN],
    "data_quality": ["normal", "flawed", "discard", UNKNOWN],
    "real_data_type": ["normal", "dagger", "test", UNKNOWN],
    "interaction_modes": ["static", "crossing", "meeting", "overtaking", "waiting", "nudge"],
    "interaction_subtypes": {"pedestrian": ["adult", "child", "elderly_with_cane"], "animal": ["dog", "cat"]},
}
SHARED_TAG_SCHEMA = {"version": 1, "adapter_version": VERSION, "dimensions": list(DIMENSIONS),
                     "scenes": SCENE_TAXONOMY, "options": SHARED_OPTIONS}


def _text(value, label, limit=2000):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        raise ValueError(f"{label} 必须为 {limit} 字以内文本")
    return value.strip()


def _number(value, label):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} 必须为非负有限数值")
    return value


def _rows(value, label):
    if not isinstance(value, list) or len(value) > 256 or any(not isinstance(row, dict) for row in value):
        raise ValueError(f"{label} 必须为记录列表（最多 256 条）")
    return value


def _scenes(value, required):
    rows = []
    for row in _rows(value, "场景"):
        primary = _text(row.get("primary"), "一级场景", 128)
        secondary = _text(row.get("secondary"), "二级场景", 128)
        if primary and primary not in SCENE_TAXONOMY:
            raise ValueError("一级场景不在共用词表内")
        if secondary and secondary not in SCENE_TAXONOMY.get(primary, ()):
            raise ValueError("二级场景与一级场景不匹配")
        if required and not (primary and secondary):
            raise ValueError("请补齐每条场景的一级和二级分类，或移除未确认的场景")
        clean = {"primary": primary, "secondary": secondary}
        site = _text(row.get("site"), "地点/场景原始标识", 256)
        if site:
            clean["site"] = site
        rows.append(clean)
    return rows


def _events(value, required, duration_s):
    rows = []
    for row in _rows(value, "动态交互"):
        event = {k: _text(row.get(k), "动态交互", 2000 if k == "evidence" else 128)
                 for k in ("object_id", "category", "subtype", "mode", "evidence")}
        category, subtype = event["category"], event["subtype"]
        if category and category not in SHARED_OPTIONS["interaction_subtypes"]:
            raise ValueError("动态交互对象类别无效")
        if subtype and subtype not in SHARED_OPTIONS["interaction_subtypes"].get(category, ()):
            raise ValueError("动态交互对象与子类不匹配")
        if event["mode"] and event["mode"] not in SHARED_OPTIONS["interaction_modes"]:
            raise ValueError("动态交互模式无效")
        for k in ("start_s", "end_s"):
            t = row.get(k)
            event[k] = None if t is None or t == "" else _number(t, "事件时间")
        if required and (any(not event[k] for k in ("object_id", "category", "subtype", "mode", "evidence"))
                         or event["start_s"] is None or event["end_s"] is None):
            raise ValueError("每条动态交互需要对象身份、类别、子类、模式、起止秒和证据")
        if event["start_s"] is not None and event["end_s"] is not None:
            if event["start_s"] > event["end_s"] or (duration_s is not None and event["end_s"] > duration_s + 1e-6):
                raise ValueError("交互时间必须位于任务段内，并按起止顺序填写")
        rows.append(event)
    return rows


def _trajectory(raw):
    """Retain only known JSON members of bounded size. Verification happens on export."""
    if not isinstance(raw, dict):
        raise ValueError("轨迹证据必须为对象")
    out = {}
    for group, names in {
        "tags": ("trajectory_type", "trajectory_length", "turning_level"),
        "source": ("algorithm", "scope", "topic", "frame", "start", "stop", "requested_start",
                   "requested_stop", "sampled", "timestamp_basis", "policy_version", "effective_start",
                   "effective_stop", "coverage_ratio", "boundary_trimmed", "leading_missing_s",
                   "trailing_missing_s", "boundary_tolerance_s", "max_boundary_missing_ratio"),
        "metrics": ("path_length_m", "total_abs_turn_deg", "turn_event_count", "min_turn_radius_m"),
    }.items():
        values = raw.get(group, {})
        if not isinstance(values, dict):
            raise ValueError("轨迹证据结构无效")
        clean = {}
        for key in names:
            value = values.get(key)
            if value is None:
                continue
            if key in ("start", "stop", "requested_start", "requested_stop", "effective_start", "effective_stop",
                       "coverage_ratio", "leading_missing_s", "trailing_missing_s", "boundary_tolerance_s",
                       "max_boundary_missing_ratio") or group == "metrics":
                clean[key] = _number(value, key)
            elif key in ("sampled", "boundary_trimmed"):
                if type(value) is not bool:
                    raise ValueError("轨迹抽样标志无效")
                clean[key] = value
            else:
                clean[key] = _text(value, key, 256)
        out[group] = clean
    for key in ("status", "reason"):
        if raw.get(key):
            out[key] = _text(raw[key], key)
    return out


def validate_shared_review(raw, *, required=False, duration_s=None):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("共用标签审核内容必须为对象")
    result = {}
    for field in ("task_type", "platform_source", "robot_type", "data_quality", "real_data_type", "training_admission"):
        value = raw.get(field)
        choices = ("admitted", "hold") if field == "training_admission" else SHARED_OPTIONS[field]
        if value is None or value == "":
            continue
        if value not in choices:
            raise ValueError(f"{field} 取值无效")
        result[field] = value
    for field in ("quality_reason", "quality_evidence", "static_evidence", "dynamic_evidence",
                  "corridor_evidence", "obstacle_3d_evidence", "training_admission_evidence"):
        if field in raw:
            result[field] = _text(raw[field], field)
    if raw.get("scene_asset") is not None:
        result["scene_asset"] = _scenes(raw["scene_asset"], required)
    if raw.get("primary_scene_index") is not None:
        index = raw["primary_scene_index"]
        if type(index) is not int or not 0 <= index < len(result.get("scene_asset", [])):
            raise ValueError("主场所必须关联同一记录内的已标注场景")
        result["primary_scene_index"] = index
    if raw.get("static_obstacle") is not None:
        counts = raw["static_obstacle"]
        if not isinstance(counts, dict) or len(counts) > 256:
            raise ValueError("静态障碍物应按类别记录实际放置数量")
        clean = {}
        for name, count in counts.items():
            key = _text(name, "静态布置类别", 128)
            if not key or key in clean or type(count) is not int or not 1 <= count <= 1000000:
                raise ValueError("静态布置类别必须唯一，各类别件数必须为正整数；已确认无布置请使用空集合")
            clean[key] = count
        result["static_obstacle"] = clean
        if required and not result.get("static_evidence"):
            raise ValueError("已确认的静态布置需要布置清单或现场证据")
    if raw.get("dynamic_obstacle") is not None:
        result["dynamic_obstacle"] = _events(raw["dynamic_obstacle"], required, duration_s)
        if required and not result["dynamic_obstacle"] and not result.get("dynamic_evidence"):
            raise ValueError("请提供无动态交互的观察依据")
    for key, evidence in (("3d_obstacle", "obstacle_3d_evidence"), ("is_narrow_corridor", "corridor_evidence")):
        if raw.get(key) is not None:
            if type(raw[key]) is not bool:
                raise ValueError(f"{key} 请选择是、否或未知")
            result[key] = raw[key]
            if required and not result.get(evidence):
                raise ValueError(f"{key} 需要可复核的几何与轨迹证据")
    if raw.get("corridor_joint_length_m") is not None:
        result["corridor_joint_length_m"] = _number(raw["corridor_joint_length_m"], "双侧净空符合条件的累计里程")
    if required and "is_narrow_corridor" in result:
        length = result.get("corridor_joint_length_m")
        if length is None or result["is_narrow_corridor"] != (length >= 0.50):
            raise ValueError("窄道判定需按双侧净空同时 ≤0.10m 的累计里程 ≥0.50m 填写")
    if raw.get("trajectory") is not None:
        result["trajectory"] = _trajectory(raw["trajectory"])
    if required:
        if not result.get("data_quality") or not result.get("quality_reason"):
            raise ValueError("请明确业务质量等级及原因；待定请选未知并注明原因")
        if result["data_quality"] != UNKNOWN and not result.get("quality_evidence"):
            raise ValueError("质量评级需要检查证据或记录引用")
        if result.get("training_admission") == "admitted" and (
            result["data_quality"] not in ("normal", "flawed") or not result.get("training_admission_evidence")
        ):
            raise ValueError("训练准入仅限有明确规则依据的正常/瑕疵样本")
    return result


def _fields(source, *keys):
    return {k: deepcopy(source[k]) for k in keys if source.get(k) is not None}


def _task(value):
    if not isinstance(value, str):
        return UNKNOWN
    value = value.strip().lower()
    if value == "locomanipulation":
        return "loco-manipulation"
    return value if value in TASK_TYPES else UNKNOWN


def _review_interval(episode, segment):
    interval = episode.get("source_window_s")
    if not isinstance(interval, (tuple, list)) or len(interval) != 2:
        markers = segment.get("markers") or {}
        interval = [segment.get("nav_start", markers.get("Nav_Start")),
                    segment.get("nav_stop", markers.get("Nav_Stop"))]
    if all(type(t) in (int, float) and math.isfinite(t) for t in interval) and 0 <= interval[0] < interval[1]:
        return list(interval)
    return None


def _pose_dimensions(verified, interval):
    if not isinstance(verified, dict):
        return {}, {"reason": "missing_verified_trajectory"}
    pose = _trajectory(verified)
    if pose.get("status") != "ready":
        return {}, {"reason": pose.get("reason") or "trajectory_unavailable"}
    source, metrics, tags = pose["source"], pose["metrics"], pose["tags"]
    length = metrics.get("path_length_m")
    if (interval is None or length is None or not source.get("frame") or
        source.get("algorithm") != "NavArena coarse.v1" or source.get("scope") != "recorded_task_segment_xy" or
        source.get("topic", "").rstrip("/").split("/")[-1] not in ("odom", "tracked_pose") or
        source.get("start", -1) < interval[0] - 0.001 or source.get("stop", math.inf) > interval[1] + 0.001 or
        not source.get("start", 0) < source.get("stop", 0)):
        return {}, {**pose, "reason": "trajectory_provenance_incomplete"}
    bucket = next((label for edge, label in ((5, "0-5m"), (15, "5-15m"), (30, "15-30m")) if length < edge), "30m+")
    if tags.get("trajectory_length") != bucket:
        return {}, {**pose, "reason": "inconsistent_path_length_bucket"}
    shape = tags.get("trajectory_type")
    turn = tags.get("turning_level")
    return {"path_length_bucket": bucket, "trajectory_type": shape if shape in ("I", "L", "U", "S", "complex") else UNKNOWN,
            "turn_severity": turn if turn in ("straight", "gentle", "moderate", "sharp") else UNKNOWN}, pose


def build_shared_metadata(episode, segment=None, *, verified_trajectory=None):
    """Project reviewed values for a newly written episode, preserving original values.

    verified_trajectory must be computed from this export's input by the server.
    A saved client preview is retained as review evidence only.
    """
    if segment is None:
        segment = episode.get("qc_annotation") or {}
    interval = _review_interval(episode, segment)
    review = validate_shared_review(segment.get("shared_review"), duration_s=interval[1]-interval[0] if interval else None)
    legacy = segment.get("tags") or {}
    collection = episode.get("collection_task") or {}
    if not isinstance(collection, dict):
        collection = {}
    values = dict.fromkeys(DIMENSIONS, UNKNOWN)
    reasons = {}

    scenes = [s for s in review.get("scene_asset", ()) if s["primary"] and s["secondary"]]
    if scenes:
        values["scene_asset"] = ["-".join(s[k] for k in ("primary", "secondary", "site") if s.get(k)) for s in scenes]
    task = review.get("task_type") or _task(segment.get("task_type") or collection.get("task_type") or episode.get("task_type"))
    values["task_type"] = task
    record_type = episode.get("record_type")
    values["platform_source"] = review.get("platform_source") or (
        record_type if record_type in ("teleop", "bodyless") else UNKNOWN)
    model = episode.get("robot_model")
    if model is None:
        model = episode.get("robot_id")
    values["robot_type"] = review.get("robot_type") or (
        model if model in ("EX001", "EX002", "M20S") else UNKNOWN)
    if values["platform_source"] == "bodyless":
        if values["robot_type"] not in (UNKNOWN, NA):
            reasons["robot_type"] = "conflicting_bodyless_source_and_model"
            values["robot_type"] = UNKNOWN
        else:
            values["robot_type"] = NA
    dagger = episode.get("dagger_reason") or collection.get("dagger_reason")
    is_dagger = bool(dagger) or collection.get("category") == "dagger" or episode.get("task_category") == "dagger"
    usage = review.get("real_data_type") or episode.get("real_data_type")
    values["real_data_type"] = usage if usage in SHARED_OPTIONS["real_data_type"] else "dagger" if is_dagger else UNKNOWN
    if is_dagger and values["real_data_type"] in ("normal", "test"):
        reasons["real_data_type"] = "conflicting_dagger_provenance_and_usage"
        values["real_data_type"] = UNKNOWN

    old_quality = segment.get("quality")
    values["data_quality"] = review.get("data_quality") or (old_quality if old_quality in ("normal", "flawed") else UNKNOWN)
    if values["data_quality"] == UNKNOWN:
        reasons["data_quality"] = review.get("quality_reason") or "pending_or_unmapped_quality"
    if "static_obstacle" in review and review.get("static_evidence"):
        if review["static_obstacle"]:
            # Raw placement categories are meaningful within the referenced
            # manifest; no shared category dictionary has been published here.
            reasons["static_obstacle"] = "dictionary_pending"
        else:
            values["static_obstacle"] = {}
    if "3d_obstacle" in review and review.get("obstacle_3d_evidence"):
        values["3d_obstacle"] = review["3d_obstacle"]
    if "dynamic_obstacle" in review:
        events = review["dynamic_obstacle"]
        if (not events and review.get("dynamic_evidence")) or (events and interval is not None and all(
            e.get("object_id") and e.get("category") and e.get("subtype") and e.get("mode") and e.get("evidence")
            and e.get("start_s") is not None and e.get("end_s") is not None for e in events)):
            values["dynamic_obstacle"] = deepcopy(events)
    if review.get("corridor_evidence") and "corridor_joint_length_m" in review and (
        review.get("is_narrow_corridor") is (review["corridor_joint_length_m"] >= .5)):
        values["is_narrow_corridor"] = review["is_narrow_corridor"]
    pose_values, pose_evidence = _pose_dimensions(verified_trajectory, interval)
    values.update(pose_values)
    if not pose_values:
        for key in ("trajectory_type", "path_length_bucket", "turn_severity"):
            reasons[key] = pose_evidence["reason"]
    elif values["trajectory_type"] == UNKNOWN:
        reasons["trajectory_type"] = "out_of_taxonomy_shape"
    # Pixel selections and local ObjectNav category IDs do not establish a
    # category in the still-unfrozen common goal dictionary.
    raw_goal = _fields(episode, "goal_object_category", "goal_object_id", "goal_type")
    if task == "pointnav" and not raw_goal.get("goal_object_category") and raw_goal.get("goal_object_id") is None:
        values["目标类型"] = NA
    else:
        reasons["目标类型"] = "dictionary_pending"
    evidence = {
        "adapter_version": VERSION, "producer": "real_robot_qc",
        "source": _fields(episode, "record_type", "robot_id", "robot_model", "scene_id", "building", "floor", "site",
                          "started_at", "task_category", "real_data_type", "source_provenance"),
        "collection_task": _fields(collection, "category", "task_type", "dagger_reason"),
        "dagger_reason": dagger, "source_window_s": interval,
        "task_type_raw": segment.get("task_type", episode.get("task_type")),
        "scene_rows": scenes, "primary_scene_index": review.get("primary_scene_index"),
        "legacy_tags": _fields(legacy, "scene_type", "robot_type", "narrow_passage", "trajectory_length",
                               "trajectory_type", "turning_level", "static_obstacles", "dynamic_obstacles"),
        "quality": {**_fields(review, "quality_reason", "quality_evidence", "training_admission",
                              "training_admission_evidence"), "legacy_grade": old_quality,
                    "approval": segment.get("status"), "audit": segment.get("shared_review_audit") or {}},
        "placement_evidence": review.get("static_evidence"),
        "placement_counts_raw": deepcopy(review.get("static_obstacle")),
        "interaction_evidence": review.get("dynamic_evidence"),
        "interaction_time_origin": "seconds_from_exported_episode_start",
        "corridor": {**_fields(review, "corridor_evidence", "corridor_joint_length_m"),
                     "both_side_clearance_m_lte": .10, "cumulative_distance_m_gte": .50},
        "obstacle_3d_evidence": review.get("obstacle_3d_evidence"),
        "trajectory": pose_evidence, "review_trajectory_preview": review.get("trajectory"),
        "goal": {**raw_goal, **_fields(segment, "category", "category_id", "object_category", "object_category_id")},
        "reasons": reasons,
        "provisional_representation": ["scene_asset", "dynamic_obstacle", "目标类型"],
    }
    return {"shared_tags": values, "shared_tag_evidence": evidence}


def build_shared_tags(episode, segment=None, *, verified_trajectory=None):
    return build_shared_metadata(episode, segment, verified_trajectory=verified_trajectory)["shared_tags"]
