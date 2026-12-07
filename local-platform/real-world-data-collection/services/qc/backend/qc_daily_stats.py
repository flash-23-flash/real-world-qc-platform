"""Daily recording and review accounting from cached catalog and SQLite only.

Recording hours describe recorded data, not staff work hours. A team's target
shortfall is deliberately not allocated to individual robots' downtime: no
staffing/shift roster exists from which to make that inference.
"""
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import json
import math
import os
import re
from qc_rejection_reasons import REJECTION_REASONS, historical_evidence

TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
HOUR = 3600.0
REASONS = {
    "machine": "机器故障", "network": "网络波动", "battery": "充电 / 换电",
    "setup": "场地 / 任务准备", "maintenance": "维护 / 调试", "break": "人员休息",
    "algorithm_test": "算法测试", "demo": "展示演示", "staffing": "人员安排",
    "other": "其他原因",
}
CHECK_REASONS = {
    "image_decode_samples": ("invalid_images", "图像解码失败 / 无效画面"),
    "invalid_frame_rate": ("invalid_images", "图像解码失败 / 无效画面"),
    "timestamp_sequence": ("timestamp_order", "消息时间戳异常"),
    "timestamp_range": ("timestamp_range", "录制时间范围异常"),
    "mcap_boundary": ("bag_not_closed", "原始包未完整闭合"),
    "recording_closed": ("recording_not_closed", "录制尚未结束"),
    "mcap_summary": ("bag_structure", "原始包结构异常"),
    "metadata": ("metadata", "录制元信息缺失 / 异常"),
    "topic_index": ("topic_index", "回放索引不可用"),
    "source_metadata_stable": ("source_changed", "检查期间原始数据发生变化"),
    "source_files_stable": ("source_changed", "检查期间原始数据发生变化"),
    "flash_assisted_storage_probe": ("storage_probe", "原始数据存储检查失败"),
}


def number(value, default=0.0):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else default
    except (TypeError, ValueError):
        return default


def instant(value):
    """Never silently assign a timezone to legacy ambiguous timestamps."""
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if result.tzinfo is not None and result.utcoffset() is not None:
            return result.astimezone(TZ)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def day_value(value):
    try:
        return date.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None


def date_range(start=None, end=None, now=None):
    today = (now or datetime.now(TZ)).astimezone(TZ).date()
    b = day_value(end) if end else today
    a = day_value(start) if start else b - timedelta(days=13) if b else None
    if a is None or b is None or a > b or (b-a).days > 366:
        raise ValueError("每日效率日期范围无效，最多查询 367 天")
    return a, b


def merge(intervals):
    out = []
    for a, b in sorted(intervals):
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(b, out[-1][1]))
        else:
            out.append((a, b))
    return out


def subtract(intervals, occupied):
    pieces = merge(intervals)
    for c, d in merge(occupied):
        result = []
        for a, b in pieces:
            if d <= a or c >= b:
                result.append((a, b))
            else:
                if a < c:
                    result.append((a, c))
                if d < b:
                    result.append((d, b))
        pieces = result
    return pieces


def length(intervals):
    return sum(b-a for a, b in intervals)


def split_days(a, b, first, last):
    """Clip first, then split at Beijing midnight, never iterate a corrupt span."""
    lo = datetime.combine(first, time(), TZ).timestamp()
    hi = datetime.combine(last + timedelta(days=1), time(), TZ).timestamp()
    a, b = max(a, lo), min(b, hi)
    while a < b:
        day = datetime.fromtimestamp(a, TZ).date()
        stop = min(b, datetime.combine(day + timedelta(days=1), time(), TZ).timestamp())
        yield day.isoformat(), a, stop
        a = stop


def recording_date(row):
    stamp = instant(row.get("recorded_at")) or instant(row.get("started_at"))
    if stamp:
        return stamp.date(), stamp
    day = day_value(row.get("recorded_date")) or day_value(row.get("started_at"))
    if not day:
        match = re.search(r"(?:^|_)(20\d{6})_\d{6}(?:_|$)", str(row.get("id") or row.get("session_id") or ""))
        if match:
            try:
                day = datetime.strptime(match[1], "%Y%m%d").date()
            except ValueError:
                pass
    return day, None


def review_instant(doc):
    # A prior approval's acceptance timestamp must not date a later rejection.
    accepted = doc.get("acceptance") or {}
    if doc.get("status") == "approved":
        return instant(accepted.get("reviewed_at")) or instant(doc.get("updated_at"))
    return instant(doc.get("updated_at"))


def history_index(history):
    from qc_review_cycles import active_review_index
    latest, completed, transitions, _, _ = active_review_index(history)
    return latest, completed, transitions


def human_findings(doc):
    """Only explicitly entered text/negative flags, never defaults or guesses."""
    found = {}
    for reason in doc.get('rejection_reasons', []):
        if reason in REJECTION_REASONS:
            found[reason] = REJECTION_REASONS[reason]
    if doc.get('rejection_note', '').strip():
        found['rejection_note:' + doc['rejection_note'].strip()] = '补充说明：' + doc['rejection_note'].strip()[:240]
    for field in ("rejection_reason", "reject_reason", "notes"):
        value = doc.get(field)
        if isinstance(value, str) and value.strip():
            label = "人工填写：" + value.strip()[:240]
            found["note:" + value.strip()] = label
    for segment in doc.get("segments") or []:
        if not isinstance(segment, dict):
            continue
        review = segment.get("review") or {}
        note = review.get("notes") or segment.get("quality_notes")
        if isinstance(note, str) and note.strip():
            found["note:" + note.strip()] = "人工填写：" + note.strip()[:240]
        if review.get("collision", segment.get("collision")) is True:
            found["collision"] = "人工标注：发生碰撞"
        if review.get("pause", segment.get("stalled")) is True:
            found["pause"] = "人工标注：停顿 / 卡顿"
        if review.get("path_optimal") is False or segment.get("non_optimal_path") is True:
            found["non_optimal_path"] = "人工标注：路径非最优"
    return found


def automatic_findings(report):
    found = {}
    for item in report.get("checks") or []:
        if not isinstance(item, dict) or item.get("status") not in {"fail", "failed", "error"}:
            continue
        name = str(item.get("name") or "unnamed_check")
        key, label = CHECK_REASONS.get(name, (name, str(item.get("label") or name)))
        found[key] = label
    if report.get("error") and report.get("overall_status", report.get("status")) in {"fail", "error"}:
        found["scan_error"] = "自动检查执行失败"
    return found


def failure_summary(latest, transitions, reports, first, last, *, technical_records=None):
    human, evidence = {}, {}
    technical_records = historical_evidence() if technical_records is None else technical_records
    categories = {}
    result = {"rejected_count": 0, "with_human_reason": 0, "without_human_reason": 0,
              "no_evidence_count": 0, "without_any_reason_or_evidence": 0,
              "missing_rejection_timestamp": 0, "stale_report_count": 0,
              "unbound_report_count": 0,
              "basis": "latest_rejected_documents_by_latest_transition_to_rejected",
              "date_basis": "当前仍不通过的记录，按最近一次变为不通过的北京时间统计；后续编辑不重复计数",
              "count_basis": "每个原因按录制去重；一条录制可有多个原因，分类数不可相加作为总条数",
              "evidence_note": "自动检查硬失败是报告证据，不等同于人工拒绝原因；待复核项和警告不算失败原因"}
    result.update(technical_classified_count=0, technical_issue_count=0,
                  stale_technical_count=0, category_note='优先使用人工所选原因；未填写的历史记录使用与源数据绑定的技术复核分类。每条每类只计一次，多选原因不可相加作为录制总数。')
    for sid, doc in latest.items():
        if doc.get("status") != "rejected":
            continue
        stamp = review_instant(transitions.get(sid, doc))
        if stamp is None:
            result["missing_rejection_timestamp"] += 1
            continue
        if not first <= stamp.date() <= last:
            continue
        result["rejected_count"] += 1
        explicit = human_findings(doc)
        result["with_human_reason" if explicit else "without_human_reason"] += 1
        for key, label in explicit.items():
            entry = human.setdefault(key, {"key": key, "label": label, "count": 0, "source": "human_document"})
            entry["count"] += 1
        report = reports.get(sid) or {}
        selected = {key for key in doc.get('rejection_reasons', []) if key in REJECTION_REASONS}
        category_source = 'human_count'
        item = technical_records.get(sid) or {}
        technical_valid = (bool(item.get('fingerprint')) and item.get('fingerprint') == report.get('source_fingerprint')
                           and bool(item.get('source_episode_sha256'))
                           and item['source_episode_sha256'] == doc.get('source_episode_sha256')
                           and item['source_episode_sha256'] == report.get('source_episode_sha256'))
        if not selected and not explicit and technical_valid:
            selected = {item['reason']} if item.get('reason') in REJECTION_REASONS else set()
            category_source = 'technical_count'
            if selected:
                result['technical_classified_count'] += 1
                if selected != {'needs_review'}:
                    result['technical_issue_count'] += 1
        elif item and not technical_valid:
            result['stale_technical_count'] += 1
        if not selected:
            selected = {'other'} if explicit else {'needs_review'}
            category_source = 'human_count' if explicit else 'unresolved_count'
        for key in selected:
            entry = categories.setdefault(key, {'key': key, 'label': REJECTION_REASONS[key], 'count': 0,
                                               'human_count': 0, 'technical_count': 0, 'unresolved_count': 0})
            entry['count'] += 1
            entry[category_source] += 1
        expected, actual = doc.get("source_episode_sha256"), report.get("source_episode_sha256")
        if expected and actual and expected != actual:
            result["stale_report_count"] += 1
            automatic = {}
        else:
            automatic = automatic_findings(report)
            if automatic and not (expected and actual):
                result["unbound_report_count"] += 1
        if not automatic:
            result["no_evidence_count"] += 1
        if not automatic and not explicit and not (technical_valid and item.get('reason') != 'needs_review'):
            result["without_any_reason_or_evidence"] += 1
        for key, label in automatic.items():
            entry = evidence.setdefault(key, {"key": key, "label": label, "count": 0, "source": "automatic_report"})
            entry["count"] += 1
    if result["without_human_reason"]:
        human["missing"] = {"key": "missing", "label": "人工标记不通过，未填写具体原因",
                            "count": result["without_human_reason"], "source": "missing_human_reason"}
    result["human"] = sorted(human.values(), key=lambda x: (-x["count"], x["key"]))
    result["evidence"] = sorted(evidence.values(), key=lambda x: (-x["count"], x["key"]))
    result['categories'] = sorted(categories.values(), key=lambda x: (-x['count'], x['key']))
    return result


def build_daily_efficiency(sessions, history, reports, idle_records, *, start_date=None,
                           end_date=None, now=None, target_hours=6):
    now = now or datetime.now(TZ)
    first, last = date_range(start_date, end_date, now)
    target = number(target_hours, -1)
    if not 0 < target <= 10000:
        raise ValueError("每日团队采集目标必须大于 0 且不超过 10000 小时")
    latest, completed, transitions = history_index(history)
    by_sid = {row.get("id") or row.get("session_id"): row for row in sessions}
    rows, per_robot = {}, {}
    counters = {"missing_recording_date": 0, "missing_recording_clock": 0,
                "missing_recording_duration": 0, "missing_qc_timestamp": 0,
                "missing_qc_duration": 0}

    def empty(day):
        return {"date": day, "collected_count": 0, "collected_hours": 0.0,
                "first_qc_count": 0, "qc_covered_hours": 0.0,
                "qc_approved_count": 0, "qc_rejected_count": 0,
                "known_idle_hours": 0.0, "unexplained_idle_hours": 0.0}

    for i in range((last-first).days+1):
        day = (first+timedelta(days=i)).isoformat()
        rows[day] = empty(day)

    def robot_row(day, robot):
        return per_robot.setdefault((day, robot), {**empty(day), "robot_id": robot})

    recording_intervals = defaultdict(list)
    for sid, row in by_sid.items():
        day, stamp = recording_date(row)
        robot = str(row.get("robot_id") or "未知机器人")
        if day is None:
            counters["missing_recording_date"] += 1
            continue
        duration = number(row.get("duration_s"), number((latest.get(sid) or {}).get("duration_s"), -1))
        if duration < 0:
            duration = 0
            if first <= day <= last:
                counters["missing_recording_duration"] += 1
        key = day.isoformat()
        if key in rows:
            rows[key]["collected_count"] += 1
            robot_row(key, robot)["collected_count"] += 1
        if stamp:
            for key, a, b in split_days(stamp.timestamp(), stamp.timestamp()+duration, first, last):
                rows[key]["collected_hours"] += (b-a)/HOUR
                robot_row(key, robot)["collected_hours"] += (b-a)/HOUR
                recording_intervals[(key, robot)].append((a, b))
        elif key in rows:
            counters["missing_recording_clock"] += 1
            rows[key]["collected_hours"] += duration/HOUR
            robot_row(key, robot)["collected_hours"] += duration/HOUR

    for sid, doc in completed.items():
        stamp = review_instant(doc)
        if stamp is None:
            counters["missing_qc_timestamp"] += 1
            continue
        key = stamp.date().isoformat()
        if key not in rows:
            continue
        catalog = by_sid.get(sid) or {}
        robot = str(catalog.get("robot_id") or doc.get("robot_id") or "未知机器人")
        duration = number(catalog.get("duration_s"), number(doc.get("duration_s"), -1))
        if duration < 0:
            duration = 0
            counters["missing_qc_duration"] += 1
        for output in (rows[key], robot_row(key, robot)):
            output["first_qc_count"] += 1
            output["qc_covered_hours"] += duration/HOUR
            output["qc_"+doc["status"]+"_count"] += 1

    idle = defaultdict(list)
    for index, record in enumerate(idle_records):
        if record.get("deleted"):
            continue
        a, b = record.get("start_s"), record.get("end_s")
        if a is None or b is None:
            start, end = instant(record.get("start_at")), instant(record.get("end_at"))
            if not start or not end:
                continue
            a, b = start.timestamp(), end.timestamp()
        try:
            a, b = float(a), float(b)
        except (ValueError, TypeError):
            continue
        if not math.isfinite(a) or not math.isfinite(b) or b <= a:
            continue
        robot = str(record.get("robot_id") or "未知机器人")
        reason = str(record.get("reason") or "other")
        for key, lo, hi in split_days(a, b, first, last):
            idle[(key, robot)].append((lo, hi, reason, str(record.get("id") or index)))

    reasons, reason_ids = {}, defaultdict(set)
    overlap_removed = 0.0
    for key in set(recording_intervals) | set(idle):
        day, robot = key
        occupied = merge(recording_intervals[key])
        accounted = []
        for a, b, reason, entry_id in sorted(idle[key]):
            pieces = subtract([(a, b)], occupied + accounted)
            seconds = length(pieces)
            overlap_removed += (b-a)-seconds
            if not seconds:
                continue
            accounted = merge(accounted+pieces)
            entry = reasons.setdefault(reason, {"reason": reason, "label": REASONS.get(reason, reason), "hours": 0.0, "count": 0})
            entry["hours"] += seconds/HOUR
            reason_ids[reason].add(entry_id)
        known = length(accounted)/HOUR
        # A pair of idle reports does not establish a working shift. Only the
        # first/last actual recording bounds can delimit unfilled gaps.
        unknown = length(subtract([(occupied[0][0], occupied[-1][1])], occupied+accounted))/HOUR if occupied else 0.0
        for output in (rows[day], robot_row(day, robot)):
            output["known_idle_hours"] += known
            output["unexplained_idle_hours"] += unknown
    for reason, entry in reasons.items():
        entry["hours"] = round(entry["hours"], 6)
        entry["count"] = len(reason_ids[reason])

    values = list(rows.values())
    for output in values:
        output.update(target_hours=target, target_pct=output["collected_hours"]/target*100,
                      shortfall_hours=max(0.0, target-output["collected_hours"]),
                      is_partial_day=output["date"] == now.astimezone(TZ).date().isoformat())
    numeric = [key for key in values[0] if key not in {"date", "target_pct", "is_partial_day"}]
    summary = {key: sum(row[key] for row in values) for key in numeric}
    summary.update(days=len(values), target_pct=summary["collected_hours"]/summary["target_hours"]*100)
    for output in values + list(per_robot.values()) + [summary]:
        for key, value in list(output.items()):
            if isinstance(value, float):
                output[key] = round(value, 6)
    return {
        "start_date": first.isoformat(), "end_date": last.isoformat(),
        "timezone": "Asia/Shanghai", "generated_at": now.astimezone(TZ).isoformat(),
        "target_scope": "team", "target_hours": target, "rows": values, "summary": summary,
        "per_robot": sorted(per_robot.values(), key=lambda row: (row["date"], row["robot_id"])),
        "missing": counters,
        "basis": {"collection": "录制条数按开始日期；采集时长按北京时间跨日拆分（仅已回传到平台的数据）",
                  "qc": "按当前有效轮次首次人工完成质检的日期去重；释放重审撤销旧计数，再次完成计入新日期，含通过与不通过，覆盖时长不是人员工时",
                  "target": "团队每日累计录制时长目标；今日为截至当前数据，不推断缺口原因",
                  "downtime": "已填报原因按全部登记区间统计；未填报空档仅限每台机器人当天首末录制之间，剔除录制及重复区间；没有排班数据，不推断全天未采时间"},
        "downtime": {"basis": "per_robot_recording_span_plus_explicit_idle", "unit": "robot_hours",
                     "known_hours": summary["known_idle_hours"], "unexplained_hours": summary["unexplained_idle_hours"],
                     "overlap_removed_hours": round(overlap_removed/HOUR, 6),
                     "reasons": sorted(reasons.values(), key=lambda entry: (-entry["hours"], entry["reason"])),
                     "note": "原因时长是机器人小时，不能直接抵扣团队目标缺口；未填报空档不能判为机器故障"},
        "rejection_reasons": failure_summary(latest, transitions, reports, first, last),
    }


def daily_efficiency_snapshot(qc, sessions, idle_store, *, start_date=None, end_date=None):
    now = datetime.now(TZ)
    first, last = date_range(start_date, end_date, now)
    with closing(qc._connect()) as con:
        con.execute("BEGIN")
        history = [json.loads(body) for body, in con.execute("SELECT body_json FROM documents ORDER BY session_id,version")]
        reports = {sid: json.loads(body) for sid, body in con.execute("SELECT session_id,report_json FROM reports")}
    lo = datetime.combine(first, time(), TZ).timestamp()
    hi = datetime.combine(last + timedelta(days=1), time(), TZ).timestamp()
    with closing(idle_store.connect()) as con:
        records = [dict(row) for row in con.execute(
            "SELECT id,robot_id,start_s,end_s,reason FROM idle_intervals WHERE deleted=0 AND start_s<? AND end_s>?",
            (hi, lo))]
    return build_daily_efficiency(sessions, history, reports, records, start_date=first.isoformat(),
        end_date=last.isoformat(), now=now, target_hours=os.environ.get("VLN_DAILY_COLLECTION_TARGET_HOURS", "6"))
