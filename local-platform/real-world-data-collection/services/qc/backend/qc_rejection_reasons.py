"""Shared rejection taxonomy and read-only, source-bound historical evidence."""
from functools import lru_cache
import json
import os
from pathlib import Path

REJECTION_REASONS = {
    'pose_gap': '位姿时间轴断档',
    'pose_coverage': '轨迹首尾覆盖不足',
    'invalid_images': '图像异常 / 解码失败',
    'trajectory_sampling': '轨迹抽样 / 检测误判',
    'odom_reset': '里程计坐标突然归零 / 跳变',
    'needs_review': '原因待复核（请说明现象）',
    'other': '其他原因',
}


def normalize_rejection(body, *, required=False):
    reasons = body.get('rejection_reasons', [])
    note = body.get('rejection_note', '')
    if not isinstance(reasons, list) or any(not isinstance(x, str) or x not in REJECTION_REASONS for x in reasons):
        raise ValueError('请选择有效的质检不通过原因')
    reasons = list(dict.fromkeys(reasons))
    if not isinstance(note, str) or len(note) > 2000:
        raise ValueError('不通过原因补充说明须为不超过 2000 字的文本')
    note = note.strip()
    if required and not reasons:
        raise ValueError('请至少选择一项质检不通过原因')
    if {'other', 'needs_review'}.intersection(reasons) and not note:
        raise ValueError('选择“其他原因”或“原因待复核”时，请填写具体说明')
    return {'rejection_reasons': reasons, 'rejection_note': note}


@lru_cache(maxsize=2)
def _read_evidence(path, mtime_ns):
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    return value.get('records', {})


def historical_evidence():
    selected = os.environ.get('VLN_QC_REJECTION_EVIDENCE')
    if not selected:
        return {}
    path = Path(selected)
    try:
        return _read_evidence(str(path), path.stat().st_mtime_ns)
    except (OSError, ValueError, TypeError):
        return {}
