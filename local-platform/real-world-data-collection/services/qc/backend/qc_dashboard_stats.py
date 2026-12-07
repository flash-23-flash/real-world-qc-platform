"""Bulk, read-only QC summaries and first-completion reviewer accounting."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from qc_review_cycles import active_review_index


def latest_snapshot(qc):
    # One consistent read instead of two database connections for every row.
    with closing(qc._connect()) as con:
        con.execute('BEGIN')
        docs = {sid: json.loads(body) for sid, body in con.execute(
            'SELECT d.session_id,d.body_json FROM documents d JOIN '
            '(SELECT session_id,MAX(version) version FROM documents GROUP BY session_id) v '
            'ON d.session_id=v.session_id AND d.version=v.version')}
        reports = {sid: json.loads(body) for sid, body in con.execute(
            'SELECT session_id,report_json FROM reports')}
    return docs, reports


def empty_document(sid):
    return {'session_id': sid, 'version': 0, 'segments': [], 'operator': '', 'status': 'draft'}


def task_category(segment, doc):
    if segment.get('task_type') == 'PointNav':
        return 'point_nav'
    words = ' '.join(str(x or '') for x in [segment.get('category'),
        segment.get('object_category'), segment.get('category_zh'),
        segment.get('instruction'), segment.get('manipulation_instruction'),
        doc.get('original_instruction'), doc.get('session_id')]).lower()
    if any(s in words for s in ('垃圾', 'trash', 'garbage', 'laji')):
        return 'pick_trash'
    if any(s in words for s in ('零食', 'snack', 'lingshi')):
        return 'take_snacks'
    return 'other'


def reviewer_daily(qc):
    buckets = {}
    seen = set()
    missing = 0
    with closing(qc._connect()) as con:
        rows = con.execute('SELECT session_id,body_json FROM documents ORDER BY session_id,version').fetchall()
    documents = [json.loads(body) for sid, body in rows]
    latest, completed, transitions, reviewers, reopened = active_review_index(documents)
    for sid, doc in completed.items():
        acceptance = doc.get('acceptance') or {}
        reviewer = reviewers.get(sid, '未署名')
        stamp = (acceptance.get('reviewed_at') if doc.get('status') == 'approved' else None) or doc.get('updated_at')
        try:
            dt = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
            if dt.tzinfo is None:
                raise ValueError('timezone missing')
            date = dt.astimezone(timezone(timedelta(hours=8))).date().isoformat()
        except (TypeError, ValueError):
            missing += 1
            continue
        key = date, reviewer
        row = buckets.setdefault(key, {'date': date, 'reviewer': reviewer,
            'records': 0, 'approved': 0, 'rejected': 0, 'segments': 0,
            'point_nav': 0, 'pick_trash': 0, 'take_snacks': 0, 'other': 0})
        row['records'] += 1
        row[doc['status']] += 1
        categories = set()
        for seg in doc.get('segments') or []:
            row['segments'] += 1
            categories.add(task_category(seg, doc))
        if not categories:
            categories.add(task_category({}, doc))
        for cat in categories:
            row[cat] += 1
    return {'timezone': 'Asia/Shanghai', 'basis': 'first_completed_review_in_active_cycle',
            'reviewer_basis': 'latest_saved_nonempty_name_in_active_cycle',
            'description': '按当前有效轮次首次完成质检的北京时间计数；释放重审后撤销旧计数，待质检期间不计完成，再次完成后计入新的日期和人员。姓名更正仅影响当前轮次，重复保存不重复计数。任务分类按录制去重，混合任务可出现在多列；包含通过与不通过。',
            'missing_timestamp_records': missing,
            'reopened_records': len(reopened), 'pending_reopened_records': len(reopened-set(completed)),
            'recompleted_records': len(reopened.intersection(completed)),
            'rows': sorted(buckets.values(), key=lambda r: (r['date'], r['reviewer']), reverse=True)}
