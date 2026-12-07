"""One shared ObjectNav taxonomy for the QC editor and persisted annotations.

Only explicit IDs select taxonomy entries. Existing free text is never guessed
into a category, including case variants such as ``chair``.
"""
from functools import lru_cache
import json
from pathlib import Path


class ObjectNavTaxonomyUnavailable(ValueError):
    """Deployment/configuration failure, not an unreadable source recording."""


@lru_cache(maxsize=1)
def categories():
    path = Path(__file__).parent / "replay_static" / "objectnav_categories.json"
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        # Complete-review treats source OSErrors as missing original MCAP data.
        # This asset is a server dependency, so keep its failure distinguishable
        # without weakening any source-file checks or guessing category labels.
        raise ObjectNavTaxonomyUnavailable(
            "ObjectNav 物体类别配置缺失或无法读取，请联系管理员恢复配置后重试；请保留当前草稿"
        ) from exc
    try:
        rows = json.loads(content)["categories"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ObjectNavTaxonomyUnavailable(
            "ObjectNav 物体类别配置损坏，请联系管理员恢复配置后重试；请保留当前草稿"
        ) from exc
    if [row["id"] for row in rows] != list(range(137)):
        raise ValueError("ObjectNav taxonomy must contain IDs 0 through 136 exactly once")
    if len({row["en"] for row in rows}) != len(rows):
        raise ValueError("duplicate ObjectNav English category")
    return {row["id"]: row for row in rows}


def _text(value, name):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 128 or "\x00" in value:
        raise ValueError(f"{name} must be text <= 128 characters")
    value.encode("utf-8", errors="strict")
    return value.strip()


def normalize_category(raw):
    """Return canonical/flat fields; an unset category is valid in drafts."""
    given_ids = [raw[key] for key in ("category_id", "object_category_id")
                 if raw.get(key) is not None]
    if any(type(value) is not int for value in given_ids):
        raise ValueError("ObjectNav category ID must be an integer or null")
    if len(set(given_ids)) > 1:
        raise ValueError("ObjectNav category IDs disagree")
    category_id = given_ids[0] if given_ids else None
    names = [_text(raw.get(key), key) for key in ("category", "object_category")]
    explicit_custom = raw.get("category_is_custom")
    if explicit_custom is not None and type(explicit_custom) is not bool:
        raise ValueError("category_is_custom must be boolean")
    custom = _text(raw.get("object_category_custom"), "object_category_custom")
    if category_id is not None:
        if category_id not in categories():
            raise ValueError("unsupported ObjectNav category ID")
        if explicit_custom:
            raise ValueError("a custom ObjectNav category cannot have a taxonomy ID")
        entry = categories()[category_id]
        if any(name and name not in {entry["en"], entry["zh"]} for name in names):
            raise ValueError("ObjectNav category name does not match its ID")
        for key, expected in (("category_en", entry["en"]), ("category_zh", entry["zh"])):
            if raw.get(key) not in (None, "", expected):
                raise ValueError(f"{key} does not match ObjectNav category ID")
        name, english, chinese = entry["en"], entry["en"], entry["zh"]
        is_custom = False
    else:
        if all(names) and names[0] != names[1]:
            raise ValueError("ObjectNav category names disagree")
        name = names[0] or names[1] or (custom if explicit_custom is not False else "")
        if explicit_custom and custom and name != custom:
            raise ValueError("custom ObjectNav category text disagrees")
        custom = custom or name
        english = chinese = ""
        is_custom = bool(name) or explicit_custom is True
    return {"category": name, "object_category": name,
            "category_id": category_id, "object_category_id": category_id,
            "category_en": english, "category_zh": chinese,
            "category_is_custom": is_custom, "object_category_custom": custom}
