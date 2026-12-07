"""Display-only DAgger metadata; never rename or edit signed recordings."""
from __future__ import annotations

DAGGER_REASONS = {
    "imminent_collision": "即将碰撞",
    "heading_deviation": "偏航",
    "unreasonable_trajectory": "轨迹不合理（类似S型）",
    "collision_recovery": "脱困（已发生碰撞）",
}


def _text(value):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:160]


def dagger_display_metadata(episode, session_id=""):
    """Recognize explicit recording metadata, with legacy ID fallback."""
    task = episode.get("collection_task")
    task = task if isinstance(task, dict) else {}
    modes = (episode.get("task_type"), episode.get("collection_category"),
             task.get("category"), task.get("task_type"))
    is_dagger = (any(_text(value).lower() == "dagger" for value in modes)
                 or _text(session_id or episode.get("run_id")).lower().startswith("dagger_"))
    if not is_dagger:
        return {}
    reason = _text(episode.get("dagger_reason")) or _text(task.get("dagger_reason"))
    label = (DAGGER_REASONS.get(reason) or _text(episode.get("dagger_reason_label"))
             or _text(task.get("dagger_reason_label")) or "原因未记录")
    return {"recording_mode": "dagger", "dagger_reason": reason,
            "dagger_reason_label": label}


def dagger_title(row):
    """Return the requested title while keeping IDs and timestamps separate."""
    if row.get("recording_mode") != "dagger":
        return None
    reason = _text(row.get("dagger_reason"))
    label = DAGGER_REASONS.get(reason) or _text(row.get("dagger_reason_label")) or "原因未记录"
    return "dagge_" + label
