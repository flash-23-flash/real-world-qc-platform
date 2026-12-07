#!/usr/bin/env python3
"""Shared QC assignments and revision-bound automatic Episode export queue.

Only sidecar SQLite/JSON files are written. Approval is never inferred from a
recording result, and a completed conversion is not a claim of training labels.
"""
from __future__ import annotations
from verified_relocations import file_identity, verify_content_digest

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

from qc_dagger_display import dagger_title
from qc_output_permissions import make_shared_output_tree, prepare_shared_output_root
from qc_episode_layout import EXPORT_LAYOUT, TASK_SLUGS, validate_export_date
from internnav_contract import (EXPORT_SCHEMA as INTERNNAV_SCHEMA, EXPORT_CONTRACT_REVISION,
                               conversion_dependencies, common_training_capabilities)
from qc_store import (SIMPLE_REVIEW_POLICY, REVIEW_TASK_TYPES, accepted_report_findings, shared_export_hold,
                      ANNOTATION_TAG_SCHEMA_VERSION, ANNOTATION_TAG_SCHEMA, validate_annotation_tags)

MAGIC = b"\x89MCAP0\r\n"
CONFIG = {"schema": "qc-approved-episodes/1", "sample_hz": 5, "all_images": True,
          "max_frames": 0, "parquet": True, "segments_only": True}
_NOT_LOADED = object()
RECORDING_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Shanghai")


def recording_date_fields(row):
    """Expose source recording dates, never the cosmetic export/batch date.

    Catalog.started_at comes from episode.json.started_at (or start_time).
    An offset-bearing timestamp is converted to China time. An original date
    alone is retained as a date, not fabricated into a timestamp. Missing or
    timezone-ambiguous metadata may use the recorder's YYYYMMDD_HHMMSS ID as a
    visibly identified date-only fallback. No date is inferred from title,
    upload time, assignment time, or file mtime.
    """
    result = {"recorded_at": None, "recorded_date": None,
              "recorded_date_source": "unknown", "recorded_timezone": "Asia/Shanghai"}
    raw = row.get("started_at")
    if isinstance(raw, str) and raw.strip():
        value = raw.strip()
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                return {**result, "recorded_date": stamp.date().isoformat(),
                        "recorded_date_source": "started_at_date_only"}
            if stamp.tzinfo is not None and stamp.utcoffset() is not None:
                stamp = stamp.astimezone(RECORDING_TIMEZONE)
                return {**result, "recorded_at": stamp.isoformat(),
                        "recorded_date": stamp.date().isoformat(), "recorded_date_source": "started_at"}
        except (ValueError, OverflowError):
            pass
    # The recorder constructs this component from datetime.now(). This is only
    # a date fallback; do not claim an exact timestamp or silently add UTC+8.
    match = re.search(r"(?:^|_)(20\d{6})_(\d{6})(?:_|$)", str(row.get("id") or row.get("session_id") or ""))
    if match:
        try:
            stamp = datetime.strptime("_".join(match.groups()), "%Y%m%d_%H%M%S")
            return {**result, "recorded_date": stamp.date().isoformat(), "recorded_date_source": "session_id"}
        except ValueError:
            pass
    return result


def recording_title_prefix(row):
    """Return a stable display prefix based on the source capture time.

    ``export_date`` is an output-batch setting and must never appear as the
    recording title's date. When the source has an offset-bearing timestamp,
    keep the full local capture time (Beijing time) so recordings made on the
    same day remain distinguishable. Date-only metadata is kept date-only;
    inventing a time would make the title look more precise than the source.
    """
    captured = recording_date_fields(row)
    recorded_at = captured.get("recorded_at")
    if recorded_at:
        try:
            stamp = datetime.fromisoformat(str(recorded_at).replace("Z", "+00:00"))
            if stamp.tzinfo is not None and stamp.utcoffset() is not None:
                stamp = stamp.astimezone(RECORDING_TIMEZONE)
                return stamp.strftime("%Y%m%d_%H%M%S")
        except (TypeError, ValueError, OverflowError):
            pass
    recorded_date = captured.get("recorded_date")
    if recorded_date:
        return str(recorded_date).replace("-", "")
    return "未知日期"


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(packed(value).encode("utf-8")).hexdigest()


def _without_added_recording_date(previous, current):
    """A new storage-only date does not change an immutable conversion result."""
    if not isinstance(previous, dict) or not isinstance(current, dict):
        return current
    old, new = previous.get("config"), current.get("config")
    if not isinstance(old, dict) or not isinstance(new, dict):
        return current
    if "recording_date" in old or "recording_date" not in new:
        return current
    try:
        date = validate_export_date(new["recording_date"])
    except (ValueError, TypeError):
        return current
    if not date:
        return current
    return {**current, "config": {key: item for key, item in new.items() if key != "recording_date"}}


def _only_recording_date_added(previous, current):
    return previous != current and previous == _without_added_recording_date(previous, current)


def _only_objectnav_path_gate_relaxed(previous, current):
    """Exact, directional admission-only upgrade; no changed QC or sensor data."""
    if not isinstance(previous, dict) or not isinstance(current, dict):
        return False
    old, new = previous.get("config"), current.get("config")
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    key = "objectnav_min_path_length_m"
    if (key in old or old.get("min_path_length_m") != 1.0
            or type(new.get(key)) not in (int, float) or new[key] != 0.0):
        return False
    return previous == {**current, "config": {k: v for k, v in new.items() if k != key}}


def _same_approval_across_code_upgrade(previous, current):
    """Keep a completed export when only compatible implementation changed.

    Source fingerprints, full document/report revisions and every other
    conversion setting, including schema/semantic-contract revision, must
    remain exact matches, except the explicit ObjectNav 1m-to-0m admission
    relaxation: already successful strict exports also pass this looser gate.
    Dependency hashes still bind queued/running jobs;
    Previously successful outputs remain valid; failed jobs remain failed
    until an explicit targeted retry asks to use the corrected implementation.
    This is not a replacement
    for current qualification: reconcile only invokes it after _payload has
    passed all current QC gates.
    """
    def approval(value):
        if not isinstance(value, dict) or not isinstance(value.get("config"), dict):
            return None
        return {**{key: item for key, item in value.items()
                   if key not in {"converter_sha256", "converter_dependencies"}},
                "config": {key: item for key, item in value["config"].items()
                           if key != "export_layout"}}
    old = approval(previous)
    new = approval(_without_added_recording_date(previous, current))
    # An export passing 60ms remains valid under the reviewed 100ms policy.
    # Keep failed jobs unchanged until an explicit retry; all other inputs match.
    if old is not None and new is not None and old['config'].get('sync_tolerance_ms') == 60.0 and new['config'].get('sync_tolerance_ms') == 100.0:
        new = {**new, 'config': {**new['config'], 'sync_tolerance_ms': 60.0}}
    return old is not None and new is not None and (old == new or _only_objectnav_path_gate_relaxed(old, new))


def now():
    return datetime.now(timezone.utc).isoformat()


def completion_message(error):
    """Actionable completion blockers while legacy queue errors stay stable."""
    message = str(error)
    translations = {
        "requires a full, passed QC report": "请先完成全量检查和人工复核",
        "requires explicit human review of the QC report": "尚未提交人工复核确认",
        "automatic QC checks are absent or failing": "自动检查项必须全部明确通过，请先处理待核验或未通过项并重新检查",
        "manual QC checks have not all passed": "人工复核项尚未全部通过",
        "requires an approved, nonempty human annotation document": "请添加实际导航任务段，并提交完成质检",
        "annotation source changed; review again": "原始录制已变化，请重新检查并核对标注",
        "source episode metadata changed; review again": "原始录制元信息已变化，请重新检查并核对标注",
        "source duration is unavailable": "录制时长无效，请重新运行全量检查",
        "every segment must be approved with normal quality": "所有任务段均需审核通过且质量为正常",
        "normal quality requires explicit no-collision/no-pause and optimal-path checks": "请明确确认各段无碰撞、无卡顿且路径最优",
        "markers must be finite and inside source duration": "导航和操作时间必须为有效数字且位于录制时长内",
        "navigation markers must be paired, ordered and non-overlapping": "请填写有效的 Nav_Start / Nav_Stop，导航结束须晚于开始（旧版审核还要求任务段不重叠）",
        "manipulation markers cannot be inside a navigation interval": "操作标记不能出现在导航时间段内，请调整分段",
        "each navigation segment requires a reviewed instruction": "每个任务段都需要填写已复核的任务指令",
        "Only PointNav and ObjectNav are currently supported for Episode conversion": "目前仅支持 PointNav 和 ObjectNav",
        "ObjectNav requires category, visible target and reachable stopping position": "ObjectNav 需填写目标类别，并确认目标可见、停止位置可操作",
        "QC report source fingerprint is stale; rescan before approval": "原始录制与检查报告不一致，请重新运行全量检查",
        "QC rescan is queued or running; wait for its report and review again": "全量检查正在排队或运行，请等待检查完成",
        "latest QC rescan did not succeed; export is blocked": "最近一次检查未成功，请重新运行全量检查",
        "QC scan queue cannot be verified; export is blocked": "无法核实检查队列状态，请联系管理员",
        "QC scan queue state is invalid; export is blocked": "检查队列状态无效，请联系管理员",
        "segment markers must be chronological": "任务段时间顺序不正确，请核对导航和操作起止时间",
        "no source MCAP files; video-only recordings cannot be converted": "原始 MCAP 文件不可用，当前不能完成转换质检",
    }
    return translations.get(message, message)


def atomic_json(path, value, *, shared_root=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    with temporary.open("x", encoding="utf-8") as stream:
        stream.write(packed(value) + "\n")
        stream.flush()
        import os
        os.fsync(stream.fileno())
    if shared_root is not None:
        make_shared_output_tree(shared_root, temporary)
    temporary.replace(path)


class QCWorkflow:
    def __init__(self, qc_store, output_root, converter=None, *, shared_output=False, export_date=""):
        self.qc = qc_store
        self.export_date = validate_export_date(export_date)
        self.root = qc_store.root
        self.output_root = Path(output_root).resolve()
        qc_store.sources.require_separate(self.output_root)
        for protected in (qc_store.dataset_root, qc_store.cache_root, qc_store.root):
            if self.output_root == protected or self.output_root.is_relative_to(protected) or protected.is_relative_to(self.output_root):
                raise ValueError("episode output must be separate from raw data, cache and QC sidecars")
        self.shared_output = bool(shared_output)
        if self.shared_output:
            # Validate the original spelling too, before Path.resolve hides links.
            prepare_shared_output_root(output_root)
        self.converter = Path(converter or Path(__file__).with_name("mcap_to_episode.py")).resolve()
        # Explicit old converters remain supported for QC interchange workflows.
        # Production uses the new adapter in both the server and worker CLI.
        self.export_schema = INTERNNAV_SCHEMA if self.converter.name == "mcap_to_internnav.py" else None
        self.path = self.root / "workflow.sqlite3"
        with closing(self._connect()) as con, con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS members (id TEXT PRIMARY KEY, name TEXT NOT NULL, ordinal INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS assignments (session_id TEXT PRIMARY KEY, member_id TEXT NOT NULL, assigned_at TEXT NOT NULL, actor TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS current_jobs (session_id TEXT PRIMARY KEY, job_id TEXT, status TEXT NOT NULL, reason TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, payload_json TEXT NOT NULL,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    owner TEXT, lease_until REAL, available_at REAL NOT NULL DEFAULT 0, error TEXT, output_json TEXT);
                CREATE INDEX IF NOT EXISTS queue_status ON jobs(status, available_at, created_at);
            """)
            for key, value in (("dataset_root", str(qc_store.dataset_root)), ("output_root", str(self.output_root))):
                prior = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
                if prior and prior[0] != value:
                    raise ValueError("workflow belongs to another " + key)
                if prior is None:
                    con.execute("INSERT OR IGNORE INTO settings VALUES (?,?)", (key, value))

    def _connect(self):
        con = sqlite3.connect(str(self.path), timeout=20)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=20000")
        con.execute("PRAGMA synchronous=FULL")
        return con

    def roster(self):
        with closing(self._connect()) as con:
            return [dict(row) for row in con.execute("SELECT id,name,ordinal FROM members ORDER BY ordinal")]

    def assign(self, sessions, members, actor="flash"):
        """Count-balanced initial allocation, never overwrite an existing owner."""
        if not isinstance(members, list) or not members or len(members) > 100:
            raise ValueError("members must be a nonempty list of at most 100 reviewers")
        clean = []
        for index, item in enumerate(members):
            if isinstance(item, str):
                item = {"id": item, "name": item}
            mid, name = item.get("id"), item.get("name")
            if not isinstance(mid, str) or not mid.strip() or len(mid) > 128 or any(ord(x) < 32 for x in mid):
                raise ValueError("invalid reviewer ID")
            if not isinstance(name, str) or not name.strip() or len(name) > 128:
                raise ValueError("invalid reviewer name")
            clean.append((mid, name, index))
        if len({x[0] for x in clean}) != len(clean):
            raise ValueError("duplicate reviewer ID")
        rows = sessions.get("sessions", []) if isinstance(sessions, dict) else sessions
        # Longest-first within equal-count rounds also reduces duration skew.
        def seconds(row):
            value = row.get("duration_s")
            return float(value) if isinstance(value, (float, int)) and math.isfinite(value) and value > 0 else 0.0
        rows = sorted(rows, key=lambda row: (-seconds(row), str(row.get("started_at") or ""), str(row["id"])))
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            existing = {r[0] for r in con.execute("SELECT id FROM members")}
            if existing and existing != {x[0] for x in clean}:
                raise ValueError("reviewer roster already exists; explicit reassignment is required to change it")
            for item in clean:
                con.execute("INSERT OR IGNORE INTO members VALUES (?,?,?)", item)
            counts = {x[0]: 0 for x in clean}
            durations = {x[0]: 0.0 for x in clean}
            for row in con.execute("SELECT member_id,COUNT(*) FROM assignments GROUP BY member_id"):
                counts[row[0]] = row[1]
            owners = dict(con.execute("SELECT session_id,member_id FROM assignments"))
            for row in rows:
                if row["id"] in owners:
                    durations[owners[row["id"]]] += seconds(row)
            for row in rows:
                if con.execute("SELECT 1 FROM assignments WHERE session_id=?", (row["id"],)).fetchone():
                    continue
                chosen = min(clean, key=lambda item: (counts[item[0]], durations[item[0]], item[2]))[0]
                con.execute("INSERT INTO assignments VALUES (?,?,?,?)", (row["id"], chosen, now(), str(actor)[:128]))
                counts[chosen] += 1
                durations[chosen] += seconds(row)
        return self.board(rows)

    def _reference(self, sid, source_ref=None):
        if source_ref:
            session = self.qc.sources.resolve(source_ref, sid)
        else:
            session = self.qc.sources.sessions().get(sid)
            if session is None:
                raise ValueError("recording is unavailable")
        raw = (session / "episode.json").read_bytes()
        episode = json.loads(raw.decode("utf-8-sig"))
        return {"source_ref": self.qc.sources.reference(session),
                "source_episode_sha256": hashlib.sha256(raw).hexdigest(),
                "robot_id": episode.get("robot_id") or session.parent.parent.name, "run_id": sid}

    def _source(self, sid, reference):
        source_ref = reference.get("source_ref")
        if not isinstance(source_ref, str) or not source_ref:
            raise ValueError("source reference is missing")
        session = self.qc.sources.resolve(source_ref, sid)
        episode_hash = hashlib.sha256((session / "episode.json").read_bytes()).hexdigest()
        if episode_hash != reference.get("source_episode_sha256"):
            raise ValueError("source episode metadata changed; review again")
        paths = sorted((session / "raw" / "bag").glob("*.mcap"))
        if not paths:
            raise ValueError("no source MCAP files; video-only recordings cannot be converted")
        fingerprint, files = hashlib.sha256(), []
        for path in paths:
            if not path.resolve().is_relative_to(session):
                raise ValueError("source MCAP resolves outside recording")
            st = file_identity(path, session)
            relative = st["path"]
            fingerprint.update(f"{relative}\0{st['size']}\0{st['mtime_ns']}".encode())
            files.append({"path": relative, "bytes": st["size"], "mtime_ns": st["mtime_ns"]})
        return {"source_ref": source_ref, "source_episode_sha256": episode_hash,
                "fingerprint": fingerprint.hexdigest(), "files": files}

    def _qualification(self, sid, reference, document, report, *, scan_status=_NOT_LOADED):
        """Authoritative QC eligibility, independent from conversion outcomes."""
        if document.get("status") == "rejected":
            raise ValueError("质检不通过：数据无效，不进行转换")
        tag_schema = document.get("tag_schema_version")
        if tag_schema is not None and (type(tag_schema) is not int or tag_schema != ANNOTATION_TAG_SCHEMA_VERSION):
            raise ValueError("标签版本已更新，请刷新页面重新确认")
        if tag_schema == ANNOTATION_TAG_SCHEMA_VERSION:
            for index, segment in enumerate(document.get("segments", [])):
                try:
                    validate_annotation_tags(segment.get("tags"), required=True, shared="shared_review" in segment)
                except ValueError as exc:
                    raise ValueError(f"任务段 {index + 1}：{exc}") from exc
        # A newly queued/running scan invalidates the previous review, even
        # before it replaces the old report. Read-only access avoids creating
        # a missing DB and never competes with the scan scheduler for writes.
        scan_path = self.qc.root / "scan_jobs.sqlite3"
        if scan_status is not _NOT_LOADED:
            # Board-only snapshot. Approval/queue/publication callers still
            # read the scan database at the point of the decision below.
            if scan_status in {'queued', 'running'}:
                raise ValueError("QC rescan is queued or running; wait for its report and review again")
            if scan_status is not None and scan_status != 'succeeded':
                raise ValueError("latest QC rescan did not succeed; export is blocked")
        elif scan_path.exists():
            try:
                uri = scan_path.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=5)) as con:
                    scan_row = con.execute("SELECT body FROM scans WHERE session_id=?", (sid,)).fetchone()
                scan = json.loads(scan_row[0]) if scan_row else {}
                if not isinstance(scan, dict):
                    raise ValueError("QC scan queue state is invalid; export is blocked")
                if scan.get("status") in {"queued", "running"}:
                    raise ValueError("QC rescan is queued or running; wait for its report and review again")
                if scan_row and scan.get("status") != "succeeded":
                    raise ValueError("latest QC rescan did not succeed; export is blocked")
            except (sqlite3.Error, json.JSONDecodeError) as exc:
                raise ValueError("QC scan queue cannot be verified; export is blocked") from exc
        if not report or report.get("mode") != "full" or report.get("overall_status") != "pass":
            raise ValueError("requires a full, passed QC report")
        if not report.get("reviewed_by") or not report.get("reviewed_at"):
            raise ValueError("requires explicit human review of the QC report")
        simple_review = (document.get("review_policy") == SIMPLE_REVIEW_POLICY
                         and report.get("review_policy") == SIMPLE_REVIEW_POLICY
                         and (document.get("acceptance") or {}).get("confirmed") is True)
        if simple_review:
            # New explicit acceptance can acknowledge soft quality findings;
            # the original findings remain unchanged in both record and export.
            accepted_report_findings(report)
        else:
            # Do not turn previously blocked/historical approvals into newly
            # eligible data just because the software policy was relaxed.
            checks = report.get("checks")
            if not isinstance(checks, list) or not checks or any(not isinstance(x, dict) or x.get("status") != "pass" for x in checks):
                raise ValueError("automatic QC checks are absent or failing")
            manual = report.get("manual_checks", [])
            if not isinstance(manual, list) or any(not isinstance(x, dict) or x.get("status") != "pass" for x in manual):
                raise ValueError("manual QC checks have not all passed")
        if document.get("status") != "approved" or not document.get("segments") or not document.get("operator"):
            raise ValueError("requires an approved, nonempty human annotation document")
        for key in ("source_ref", "source_episode_sha256"):
            if document.get(key) != reference.get(key):
                raise ValueError("annotation source changed; review again")
        # Preserve pre-upgrade approved history when the field was absent,
        # but every newly scanned report binds both MCAP and episode metadata.
        if "source_episode_sha256" in report and report["source_episode_sha256"] != reference.get("source_episode_sha256"):
            raise ValueError("source episode metadata changed; review again")
        duration = report.get("duration_s")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration <= 0:
            raise ValueError("source duration is unavailable")
        previous_stop = -1.0
        segments = []
        for segment in document["segments"]:
            if segment.get("status") != "approved" or (not simple_review and segment.get("quality") != "normal"):
                raise ValueError("every segment must be approved with normal quality")
            review = segment.get("review", {})
            if not simple_review and (review.get("collision") is not False or review.get("pause") is not False or review.get("path_optimal") is not True):
                raise ValueError("normal quality requires explicit no-collision/no-pause and optimal-path checks")
            markers = segment.get("markers", {})
            for marker, value in markers.items():
                if simple_review and marker not in {"Nav_Start", "Nav_Stop"}:
                    continue
                if value is not None and (isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not 0 <= value <= duration + 0.001):
                    raise ValueError("markers must be finite and inside source duration")
            start, stop = markers.get("Nav_Start"), markers.get("Nav_Stop")
            if start is None or stop is None or stop <= start or (not simple_review and start < previous_stop):
                raise ValueError("navigation markers must be paired, ordered and non-overlapping")
            if not simple_review and any(markers.get(k) is not None and start < markers[k] < stop for k in ("Manu_Start", "Manu_Stop")):
                raise ValueError("manipulation markers cannot be inside a navigation interval")
            previous_stop = stop
            if not segment.get("instruction", "").strip():
                raise ValueError("each navigation segment requires a reviewed instruction")
            task = segment.get("task_type")
            if task not in TASK_SLUGS and not ("shared_review" in segment and task in REVIEW_TASK_TYPES):
                raise ValueError("Only PointNav and ObjectNav are currently supported for Episode conversion")
            if task == "ObjectNav" and (not segment.get("category") or (not simple_review and (not segment.get("object_visible") or not segment.get("object_reachable")))):
                raise ValueError("ObjectNav requires category, visible target and reachable stopping position")
            segments.append(segment)
        source = self._source(sid, reference)
        if source["fingerprint"] != report.get("source_fingerprint"):
            raise ValueError("QC report source fingerprint is stale; rescan before approval")
        return source, segments

    def _payload(self, sid, reference):
        document = self.qc.document(sid, reference)["document"]
        report = self.qc.report(sid)
        source, segments = self._qualification(sid, reference, document, report)
        hold = shared_export_hold(document)
        if hold:
            raise ValueError(hold)
        stable_reference = {key: reference[key] for key in ("source_ref", "source_episode_sha256")}
        config = dict(CONFIG)
        if self.export_date:
            config.update(export_layout=EXPORT_LAYOUT, export_date=self.export_date)
            # Group by source capture day (China time), never conversion time
            # or the cosmetic batch/title date. Re-review keeps the same day.
            metadata = json.loads((self.qc.sources.resolve(source["source_ref"], sid) / "episode.json").read_text(encoding="utf-8-sig"))
            captured = recording_date_fields({"id": sid, "started_at": metadata.get("started_at") or metadata.get("start_time")})
            if not captured["recorded_date"]:
                raise ValueError("original recording date is unavailable; cannot classify Episode by date")
            config["recording_date"] = validate_export_date(captured["recorded_date"].replace("-", ""))
        if self.export_schema:
            config.update(export_schema=self.export_schema, export_contract_revision=EXPORT_CONTRACT_REVISION,
                          min_duration_s=5.0,
                          min_path_length_m=1.0, sync_tolerance_ms=100.0)
            if any(segment["task_type"] == "ObjectNav" for segment in segments):
                # Reviewed near-target ObjectNav episodes can legitimately
                # travel less than 1m. Keep PointNav and every other gate intact.
                config["objectnav_min_path_length_m"] = 0.0
            if document.get("review_policy") == SIMPLE_REVIEW_POLICY:
                # An accepted short/near-target task is not invalid just for
                # being <5s or <1m. The converter still requires usable frames,
                # real odometry/TF, synchronized images and valid output schema.
                config.update(min_duration_s=0.0, min_path_length_m=0.0,
                              objectnav_min_path_length_m=0.0)
        payload = {"session_id": sid, "reference": stable_reference, "source": source,
                "document": document, "report": report, "segments": segments,
                "converter_sha256": hashlib.sha256(self.converter.read_bytes()).hexdigest(), "config": config}
        if self.export_schema:
            payload["converter_dependencies"] = self.converter_dependencies()
        return payload

    def converter_dependencies(self):
        return conversion_dependencies(self.converter.parent) if self.export_schema else {}

    def _display_completion_state(self, sid, document, report, conversion, job, *, scan_status):
        """Display saved review evidence only; never authorizes a write/export.

        An immutable current job proves that this exact document/report pair
        previously passed live qualification. A new revision, release, rescan,
        or blocked/stale job removes that proof until strict reconcile runs.
        Raw source availability is deliberately not rechecked by the board.
        """
        def blocked(reason):
            return {"qc_completed": False, "completion_blocker": completion_message(reason)[:1000]}

        if document.get("status") == "rejected":
            return {"qc_completed": False, "qc_rejected": True,
                    "completion_blocker": "质检不通过：数据无效，不进行转换"}
        if not report or report.get("mode") != "full" or report.get("overall_status") != "pass":
            return blocked("requires a full, passed QC report")
        if document.get("status") != "approved" or not document.get("segments") or not document.get("operator"):
            return blocked("requires an approved, nonempty human annotation document")
        if not report.get("reviewed_by") or not report.get("reviewed_at"):
            return blocked("requires explicit human review of the QC report")
        if scan_status in {"queued", "running"}:
            return blocked("QC rescan is queued or running; wait for its report and review again")
        if scan_status is not None and scan_status != "succeeded":
            return blocked("latest QC rescan did not succeed; export is blocked")
        hold = shared_export_hold(document)
        acceptance = document.get("acceptance") or {}
        if (hold and acceptance.get("confirmed") is True and acceptance.get("reviewed_at") == report.get("reviewed_at")
                and acceptance.get("reviewed_by") == report.get("reviewed_by")
                and document.get("source_episode_sha256") == report.get("source_episode_sha256")
                and conversion.get("status") == "blocked" and conversion.get("reason") == hold):
            return {"qc_completed": True, "completion_blocker": "", "conversion_hold": hold}
        if (conversion.get("status") not in {"queued", "running", "succeeded", "failed"}
                or job.get("status") != conversion.get("status")
                or job.get("id") != conversion.get("job_id") or job.get("session_id") != sid):
            return blocked(conversion.get("reason") or "当前审核版本等待后台核验；历史转换不代表本次质检完成")
        try:
            payload = json.loads(job.get("payload_json") or "null")
            if (not isinstance(payload, dict) or payload.get("session_id") != sid
                    or digest(payload) != job.get("id")
                    or payload.get("document") != document or payload.get("report") != report):
                return blocked("审核或检查报告已更新，等待后台核验当前版本")
            reference, source = payload.get("reference"), payload.get("source")
            if not isinstance(reference, dict) or not isinstance(source, dict):
                return blocked("当前任务缺少已核验的录制标识")
            for key in ("source_ref", "source_episode_sha256"):
                value = document.get(key)
                if not isinstance(value, str) or not value or reference.get(key) != value or source.get(key) != value:
                    return blocked("annotation source changed; review again")
            if ("source_episode_sha256" in report
                    and report["source_episode_sha256"] != reference["source_episode_sha256"]):
                return blocked("source episode metadata changed; review again")
            fingerprint = report.get("source_fingerprint")
            if not isinstance(fingerprint, str) or not fingerprint or source.get("fingerprint") != fingerprint:
                return blocked("QC report source fingerprint is stale; rescan before approval")
        except (ValueError, TypeError, KeyError):
            return blocked("当前任务的审核依据无法解析，等待后台核验")
        return {"qc_completed": True, "completion_blocker": "",
                "completion_basis": "persisted_current_review_and_job"}

    def completion_state(self, sid, document=None, report=_NOT_LOADED, *, scan_status=_NOT_LOADED):
        document = document if document is not None else self.qc.document(sid, {})["document"]
        if document.get("status") == "rejected":
            return {"qc_completed": False, "qc_rejected": True,
                    "completion_blocker": "质检不通过：数据无效，不进行转换"}
        report = self.qc.report(sid) if report is _NOT_LOADED else report
        # Most board rows are unfinished. Avoid CPFS/stat and scan-DB reads
        # until both actual approvals and a nonempty annotation are present.
        if not report or report.get("mode") != "full" or report.get("overall_status") != "pass":
            return {"qc_completed": False, "completion_blocker": completion_message("requires a full, passed QC report")}
        if document.get("status") != "approved" or not document.get("segments") or not document.get("operator"):
            return {"qc_completed": False, "completion_blocker": completion_message("requires an approved, nonempty human annotation document")}
        reference = {key: document.get(key) for key in ("source_ref", "source_episode_sha256")}
        try:
            self._qualification(sid, reference, document, report, scan_status=scan_status)
            return {"qc_completed": True, "completion_blocker": "", "conversion_hold": shared_export_hold(document)}
        except (ValueError, OSError, KeyError, TypeError) as exc:
            return {"qc_completed": False, "completion_blocker": completion_message(exc)[:1000]}

    def reject(self, sid, body, reference):
        result = self.qc.reject_review(sid, body, reference)
        result["workflow"] = self.reconcile(sid, reference)
        return result

    def complete(self, sid, body, reference):
        """Commit both approvals together, then enqueue the exact revision."""
        try:
            result = self.qc.complete_review(sid, body, reference, self._qualification)
        except (ValueError, TypeError) as exc:
            raise ValueError(completion_message(exc)) from exc
        except OSError as exc:
            raise ValueError("无法读取原始录制，请确认归档文件仍可访问后重新检查") from exc
        try:
            result["workflow"] = self.reconcile(sid, reference)
        except Exception as exc:
            # QC completion is committed independently from the conversion
            # queue. The worker's durable reconcile loop will retry enqueueing.
            result["workflow"] = {"status": "pending", "reason": "质检已保存，后台将重试加入转换队列",
                                  "error": type(exc).__name__}
        result.update(self.completion_state(sid))
        return result

    def display_record(self, row, document=None):
        """Build a recording-time title without changing source or output data."""
        doc = document if document is not None else self.qc.document(row["id"], {})["document"]
        tasks = sorted({s.get("task_type") for s in doc.get("segments", [])
                        if s.get("task_type") in REVIEW_TASK_TYPES | {"PersonFollowing", "InstructionFollow"}})
        original = row.get("original_title", row.get("title") or row["id"])
        # Keep source instructions searchable and don't guess a task type from
        # a robot's generic MobileManipulation recording metadata.
        task_label = "+".join(tasks) if tasks else "待标注"
        result = {**row, "original_title": original,
                  "task_types": tasks,
                  "title": dagger_title(row) or f"{recording_title_prefix(row)}_{task_label}_{original}",
                  **recording_date_fields(row)}
        # Keep the export batch date available for conversion/output grouping,
        # but never use it as a display-title prefix.
        if self.export_date:
            result["batch_date"] = self.export_date
        return result

    def _write_ready_index(self, con):
        if os.environ.get("VLN_QC_DEFER_READY_INDEX") == "1":
            # This local outbox contains only a request, never uncommitted
            # training rows. Publication must regenerate from committed SQL.
            # Never wait for a shared-filesystem write while holding its DB lock.
            atomic_json(self.root / "ready_index_outbox" / "pending.json", {
                "schema": "qc-ready-index-deferred/1", "requested_at": now(),
                "source_db": str(self.path),
                "ready_index_path": str(self.output_root / "ready.json"),
                "regenerate_from_committed_db": True, "publication_state": "pending"})
            return
        rows = []
        for row in con.execute("SELECT j.id,j.session_id,j.output_json,j.payload_json FROM jobs j JOIN current_jobs c ON c.job_id=j.id WHERE c.status='succeeded' AND j.status='succeeded'"):
            value = json.loads(row["output_json"] or "{}")
            if self.export_schema:
                payload = json.loads(row["payload_json"])
                datasets = value.get("datasets", value.get("segments", []))
                # During schema migration do not advertise remaining old QC
                # packages as training exports, even before their reconcile.
                if (payload.get("config", {}).get("export_schema") != self.export_schema
                        or value.get("export_schema") != self.export_schema
                        or value.get("training_ready") is not True or not datasets
                        or any(item.get("export_schema") != self.export_schema
                               or item.get("training_ready") is not True for item in datasets)):
                    continue
            rows.append({"session_id": row["session_id"], "job_id": row["id"], **value})
        atomic_json(self.output_root / "ready.json", {"schema": CONFIG["schema"], "updated_at": now(),
                    "raw_read_only": True, "export_schema": self.export_schema,
                    "training_ready": bool(rows) and all(row.get("training_ready") is True for row in rows),
                    "training_capabilities": common_training_capabilities(rows),
                    "training_readiness_scope": "declared_capabilities_only",
                    "recordings": rows},
                    shared_root=self.output_root if self.shared_output else None)

    def reconcile(self, sid, reference, *, retry_failed_job_id=None):
        """Reconcile revisions; explicitly retry changed-policy failures by CAS.

        An admission-only relaxation does not automatically restart unrelated
        old failures. A targeted retry must name the still-current failed job;
        its immutable failed snapshot/attempt history remains available.
        """
        try:
            payload = self._payload(sid, reference)
            job_id, status, reason = digest(payload), "queued", ""
        except (ValueError, OSError, KeyError) as exc:
            payload, job_id, status, reason = None, None, "blocked", str(exc)[:1000]
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            prior = con.execute("SELECT * FROM current_jobs WHERE session_id=?", (sid,)).fetchone()
            if retry_failed_job_id is not None:
                failed = con.execute("SELECT status FROM jobs WHERE id=? AND session_id=?",
                                     (retry_failed_job_id, sid)).fetchone()
                if (not prior or prior["job_id"] != retry_failed_job_id or prior["status"] != "failed"
                        or not failed or failed["status"] != "failed"):
                    raise ValueError("retry conflicts with the current failed conversion; refresh first")
                if not payload:
                    raise ValueError("conversion is no longer eligible: " + reason)
                if job_id == retry_failed_job_id:
                    raise ValueError("retry requires a changed conversion payload; failure history was preserved")
            if (payload and prior and prior["status"] == "failed" and prior["job_id"] != job_id
                    and retry_failed_job_id is None):
                failed = con.execute("SELECT payload_json FROM jobs WHERE id=? AND status='failed'",
                                     (prior["job_id"],)).fetchone()
                if failed:
                    prior_payload = json.loads(failed["payload_json"])
                    if (_only_recording_date_added(prior_payload, payload)
                            or _only_objectnav_path_gate_relaxed(prior_payload, _without_added_recording_date(prior_payload, payload))
                            or _same_approval_across_code_upgrade(prior_payload, payload)):
                        job_id, payload = prior["job_id"], prior_payload
            if payload and prior and prior["status"] == "succeeded" and prior["job_id"] != job_id:
                completed = con.execute(
                    "SELECT payload_json,output_json FROM jobs WHERE id=? AND session_id=? AND status='succeeded'",
                    (prior["job_id"], sid)).fetchone()
                if completed and completed["output_json"]:
                    try:
                        prior_payload = json.loads(completed["payload_json"])
                    except (TypeError, ValueError):
                        prior_payload = None
                    if _same_approval_across_code_upgrade(prior_payload, payload):
                        # A deployment must not re-export all previously
                        # completed data. Preserve its immutable job payload,
                        # paths and ready index until actual QC/input changes.
                        job_id, payload = prior["job_id"], prior_payload
            if prior and prior["job_id"] and prior["job_id"] != job_id:
                con.execute("UPDATE jobs SET status='stale',updated_at=? WHERE id=?", (now(), prior["job_id"]))
            if payload:
                row = con.execute("SELECT status,error FROM jobs WHERE id=?", (job_id,)).fetchone()
                if row is None:
                    con.execute("INSERT INTO jobs(id,session_id,payload_json,status,created_at,updated_at) VALUES (?,?,?,'queued',?,?)",
                                (job_id, sid, packed(payload), now(), now()))
                    status, reason = "queued", ""
                else:
                    status, reason = row["status"], row["error"] or ""
            # Repeated poll/reconcile of an unchanged revision is read-only.
            # Hundreds of no-op REPLACE/fsync cycles on CPFS held up reviewers.
            if not prior or (prior["job_id"], prior["status"], prior["reason"]) != (job_id, status, reason):
                con.execute("INSERT OR REPLACE INTO current_jobs VALUES (?,?,?,?,?)", (sid, job_id, status, reason, now()))
            if prior and prior["status"] == "succeeded" and prior["job_id"] != job_id:
                self._write_ready_index(con)
        return {"session_id": sid, "status": status, "reason": reason, "job_id": job_id}

    def board(self, sessions):
        rows = sessions.get("sessions", []) if isinstance(sessions, dict) else sessions
        with closing(self._connect()) as con:
            assigned = {row["session_id"]: dict(row) for row in con.execute("SELECT * FROM assignments")}
            current = {row["session_id"]: dict(row) for row in con.execute("SELECT * FROM current_jobs")}
            jobs = {row["id"]: dict(row) for row in con.execute("SELECT id,session_id,status,attempts,output_json,payload_json FROM jobs WHERE id IN (SELECT job_id FROM current_jobs)")}
        scan_states = {}
        scan_path = self.qc.root / "scan_jobs.sqlite3"
        if scan_path.is_file():
            try:
                with closing(sqlite3.connect(scan_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as scans:
                    scan_states = {sid: json.loads(body).get("status", "unknown")
                                   for sid, body in scans.execute("SELECT session_id,body FROM scans")}
            except (sqlite3.Error, ValueError, AttributeError):
                scan_states = {row["id"]: "unknown" for row in rows}
        from qc_dashboard_stats import latest_snapshot, empty_document
        docs, reports = latest_snapshot(self.qc)
        out = []
        members = self.roster()
        summary = {"total": len(rows), "assigned": 0, "passed": 0, "converted": 0}
        for row in rows:
            sid = row["id"]
            report = reports.get(sid)
            doc = docs.get(sid, empty_document(sid))
            conversion = current.get(sid, {"status": "blocked", "reason": "waiting for approved full QC", "job_id": None})
            job = jobs.get(conversion.get("job_id"), {})
            completion = self._display_completion_state(sid, doc, report, conversion, job,
                                                        scan_status=scan_states.get(sid))
            conversion = {**conversion, "attempts": job.get("attempts", 0), "output": json.loads(job["output_json"]) if job.get("output_json") else None}
            assignment = assigned.get(sid, {})
            scan_status = scan_states.get(sid) or (
                (report.get("status") or report.get("overall_status"))
                if report and (report.get("status") or report.get("overall_status")) in {"queued", "running"}
                else "succeeded" if report else "not_scanned")
            out.append({**self.display_record(row, doc), **recording_date_fields(row),
                        "session_id": sid, "member_id": assignment.get("member_id"),
                        "assigned_at": assignment.get("assigned_at"), "qc_status": report.get("overall_status") if report else "not_scanned",
                        "annotation_status": doc.get("status", "draft"), "annotation_version": doc.get("version", 0),
                        "document_version": doc.get("version", 0),
                        "segment_count": len(doc.get("segments", [])), "scan_status": scan_status,
                        **completion,
                        "report_updated_at": report.get("updated_at") if report else None,
                        "reviewed_by": report.get("reviewed_by") if report else None, "conversion": conversion})
            summary["assigned"] += bool(assignment)
            summary["passed"] += completion["qc_completed"]
            summary["converted"] += conversion["status"] == "succeeded"
        for member in members:
            subset = [row for row in out if row["member_id"] == member["id"]]
            member.update(assigned=len(subset), passed=sum(row["qc_completed"] for row in subset),
                          converted=sum(row["conversion"]["status"] == "succeeded" for row in subset))
        return {"members": members, "assignments": out, "summary": summary, "output_root": str(self.output_root),
                "export_date": self.export_date, "export_layout": EXPORT_LAYOUT if self.export_date else "legacy",
                "export_schema": self.export_schema, "auto_conversion": True,
                "training_ready": bool(self.export_schema) and summary["converted"] > 0
                                  and all((row["conversion"].get("output") or {}).get("training_ready") is True
                                          for row in out if row["conversion"]["status"] == "succeeded"),
                "updated_at": now()}

    def analytics(self, sessions, *, start_date=None, end_date=None):
        """Return a compact, read-only QC analysis view for the dashboard.

        This intentionally derives every value from the existing recording
        catalog and QC sidecars.  It never scans MCAP payloads and never
        changes workflow state, so the dashboard can be refreshed freely by
        multiple reviewers.  Dates are recording dates (Asia/Shanghai), not
        upload or conversion dates.
        """
        rows = sessions.get("sessions", []) if isinstance(sessions, dict) else list(sessions or [])
        start_date = str(start_date or "")[:10]
        end_date = str(end_date or "")[:10]

        def number(value, default=0.0):
            try:
                value = float(value)
            except (TypeError, ValueError):
                return default
            return value if math.isfinite(value) else default

        def inc(mapping, key, amount=1):
            key = str(key or "未填写")
            mapping[key] = mapping.get(key, 0) + amount

        from qc_dashboard_stats import latest_snapshot, empty_document
        docs, reports = latest_snapshot(self.qc)
        quality = {"normal": 0, "flawed": 0, "discard": 0, "error": 0, "pending": 0, "unknown": 0}
        task_types, categories, failures, daily = {}, {}, {}, {}
        timeline_days = {}
        total = {"records": 0, "bytes": 0, "duration_s": 0.0,
                 "annotated": 0, "unannotated": 0, "qc_passed": 0,
                 "qc_failed": 0, "qc_pending": 0, "converted": 0,
                 "conversion_failed": 0}
        records = []
        tag_fields = [dict(f) for f in ANNOTATION_TAG_SCHEMA["fields"]
                      if f["key"] not in {"task_label", "obstacle_count"}]
        tag_fields += [{"key": k, "label": label, "options": []} for k, label in
                       [("static_obstacles", "静态障碍物数量"), ("dynamic_obstacles", "动态障碍物数量")]]
        tag_counts = {f["key"]: {} for f in tag_fields}
        tag_filled = {f["key"]: 0 for f in tag_fields}
        segment_count = 0
        human_review = {"approved": 0, "rejected": 0, "pending": 0}
        robots = {}
        for row in rows:
            date_info = recording_date_fields(row)
            recorded_date = date_info.get("recorded_date") or "未知日期"
            if start_date and recorded_date != "未知日期" and recorded_date < start_date:
                continue
            if end_date and recorded_date != "未知日期" and recorded_date > end_date:
                continue
            sid = row.get("id") or row.get("session_id")
            try:
                document = docs.get(sid, empty_document(sid))
            except Exception:
                document = {}
            try:
                report = reports.get(sid) or {}
            except Exception:
                report = {}
            segments = document.get("segments") if isinstance(document, dict) else []
            segments = segments if isinstance(segments, list) else []
            duration = number(row.get("duration_s"))
            total["records"] += 1
            total["bytes"] += int(number(row.get("size_bytes")))
            total["duration_s"] += duration
            review = document.get("status", "draft")
            human_review[review if review in {"approved", "rejected"} else "pending"] += 1
            robot = robots.setdefault(str(row.get("robot_id") or "未知机器人"),
                                     {"records": 0, "duration_s": 0, "approved": 0, "rejected": 0})
            robot["records"] += 1
            robot["duration_s"] += duration
            robot["approved"] += int(review == "approved")
            robot["rejected"] += int(review == "rejected")
            annotated = bool(segments)
            total["annotated" if annotated else "unannotated"] += 1
            state = str(report.get("overall_status") or report.get("status") or "not_scanned")
            if document.get("status") == "rejected":
                state = "fail"
            if state == "pass":
                total["qc_passed"] += 1
            elif state in {"fail", "error"}:
                total["qc_failed"] += 1
            else:
                total["qc_pending"] += 1
            conversion = row.get("conversion") or {}
            conversion_state = conversion.get("status")
            if conversion_state == "succeeded":
                total["converted"] += 1
            elif conversion_state == "failed":
                total["conversion_failed"] += 1
                inc(failures, "转换失败：" + str(conversion.get("reason") or "未记录原因"))
            day = daily.setdefault(recorded_date, {"records": 0, "bytes": 0,
                "duration_s": 0.0, "annotated": 0, "qc_passed": 0,
                "qc_failed": 0, "converted": 0})
            day["records"] += 1; day["bytes"] += int(number(row.get("size_bytes")))
            day["duration_s"] += duration; day["annotated"] += int(annotated)
            day["qc_passed"] += int(state == "pass"); day["qc_failed"] += int(state in {"fail", "error"})
            day["converted"] += int(conversion_state == "succeeded")

            # Keep the timeline grounded in the original capture timestamp.
            # Date-only/session-id fallbacks intentionally do not become fake
            # clock times, so the UI can distinguish an unknown time from 00:00.
            timeline_entry = None
            recorded_at = date_info.get("recorded_at")
            if recorded_at:
                try:
                    stamp = datetime.fromisoformat(str(recorded_at).replace("Z", "+00:00"))
                    if stamp.tzinfo is None or stamp.utcoffset() is None:
                        raise ValueError("recording timestamp has no timezone")
                    stamp = stamp.astimezone(RECORDING_TIMEZONE)
                    end_stamp = stamp + timedelta(seconds=max(0.0, duration))
                    timeline_entry = {
                        "id": sid, "title": row.get("title") or sid,
                        "robot_id": row.get("robot_id") or "未知机器人",
                        "start_at": stamp.isoformat(), "end_at": end_stamp.isoformat(),
                        "start_minute": round(stamp.hour * 60 + stamp.minute + stamp.second / 60.0, 3),
                        "end_minute": round(end_stamp.hour * 60 + end_stamp.minute + end_stamp.second / 60.0, 3),
                        "duration_s": duration, "qc_status": state,
                    }
                    timeline_days.setdefault(recorded_date, []).append(timeline_entry)
                except (TypeError, ValueError, OverflowError):
                    timeline_entry = None
            for segment in segments:
                if not isinstance(segment, dict):
                    continue
                segment_count += 1
                tags = segment.get("tags") or {}
                for field in tag_fields:
                    value = tags.get(field["key"])
                    if value is None or value == "" or value == [] or value == "unknown":
                        continue
                    tag_filled[field["key"]] += 1
                    options = {json.dumps(o["value"], ensure_ascii=False): o["label"]
                               for o in field.get("options", [])}
                    values = value if isinstance(value, list) else [value]
                    for item in set(json.dumps(v, ensure_ascii=False) for v in values):
                        label = options.get(item, str(json.loads(item)))
                        inc(tag_counts[field["key"]], label)
                task = segment.get("task_type") or "未填写"
                inc(task_types, task)
                category = (segment.get("category") or segment.get("object_category")
                            or segment.get("category_zh") or segment.get("category_en"))
                if category:
                    inc(categories, category)
                q = (segment.get("shared_review") or {}).get("data_quality") or segment.get("quality") or "unknown"
                quality[q if q in quality else "unknown"] += 1
            # Warnings are evidence shown in the report but do not make a
            # passed QC report a failed one.  Count only hard check failures
            # here; the report's overall status still drives pass/pending.
            bad_checks = [item for item in report.get("checks", [])
                          if isinstance(item, dict) and item.get("status") not in {"pass", "passed", "warning", "warn"}]
            if state in {"fail", "error"} or bad_checks:
                if bad_checks:
                    for item in bad_checks:
                        inc(failures, item.get("message") or item.get("label") or item.get("name") or "检查未通过")
                elif report.get("error"):
                    inc(failures, report.get("error"))
                else:
                    inc(failures, "全量质检未通过")
            records.append({"id": sid, "title": row.get("title") or sid,
                            "robot_id": row.get("robot_id") or "未知机器人",
                            "recorded_at": date_info.get("recorded_at"),
                            "recorded_date_source": date_info.get("recorded_date_source"),
                            "start_at": timeline_entry.get("start_at") if timeline_entry else None,
                            "end_at": timeline_entry.get("end_at") if timeline_entry else None,
                            "recorded_date": recorded_date, "duration_s": duration,
                            "task_types": sorted({s.get("task_type") for s in segments if isinstance(s, dict) and s.get("task_type")}),
                            "quality": {q: sum(1 for s in segments if isinstance(s, dict) and ((s.get("shared_review") or {}).get("data_quality") or s.get("quality") or "unknown") == q) for q in quality},
                            "qc_status": state, "annotation_status": document.get("status", "draft"),
                            "conversion_status": conversion_state or "not_queued"})
        timeline = []
        for date, episodes in sorted(timeline_days.items()):
            episodes = sorted(episodes, key=lambda item: (item["start_minute"], item["id"]))
            active_s = sum(float(item["duration_s"]) for item in episodes)
            first_start = min(item["start_minute"] for item in episodes)
            last_end = max(item["end_minute"] for item in episodes)
            span_s = max(0.0, (last_end - first_start) * 60.0)
            timeline.append({"date": date, "episodes": episodes,
                             "episode_count": len(episodes),
                             "active_s": round(active_s, 3),
                             "span_s": round(span_s, 3),
                             "idle_s": round(max(0.0, span_s - active_s), 3),
                             "first_start_at": episodes[0]["start_at"],
                             "last_end_at": max(episodes, key=lambda item: item["end_minute"])["end_at"]})
        return {"human_review": human_review,
                "robots": [{"label": k, **v} for k, v in sorted(robots.items())],
                "tag_statistics": {"segments": segment_count, "fields": [
                    {"key": f["key"], "label": f["label"], "filled": tag_filled[f["key"]],
                     "missing": segment_count - tag_filled[f["key"]],
                     "values": sorted(({"label": k, "count": v} for k, v in tag_counts[f["key"]].items()),
                                      key=lambda x: (-x["count"], x["label"]))}
                    for f in tag_fields]},
                "summary": {**total, "hours": round(total["duration_s"] / 3600.0, 3),
                             "gigabytes": round(total["bytes"] / (1024 ** 3), 3)},
                "quality": quality,
                "task_types": sorted(({"label": k, "count": v} for k, v in task_types.items()), key=lambda x: (-x["count"], x["label"])),
                "categories": sorted(({"label": k, "count": v} for k, v in categories.items()), key=lambda x: (-x["count"], x["label"])),
                "failure_reasons": sorted(({"label": k, "count": v} for k, v in failures.items()), key=lambda x: (-x["count"], x["label"])),
                "daily": [{"date": k, **v, "hours": round(v["duration_s"] / 3600.0, 3)} for k, v in sorted(daily.items())],
                "timeline": timeline,
                "records": records, "filters": {"start_date": start_date or None, "end_date": end_date or None},
                "updated_at": now()}

    def claim(self, owner, lease_seconds=300):
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            stamp = time.time()
            con.execute("UPDATE jobs SET status=CASE WHEN attempts>=3 THEN 'failed' ELSE 'queued' END,error='worker lease expired',owner=NULL WHERE status='running' AND lease_until<?", (stamp,))
            con.execute("UPDATE current_jobs SET status=(SELECT status FROM jobs WHERE id=current_jobs.job_id),reason=COALESCE((SELECT error FROM jobs WHERE id=current_jobs.job_id),'') WHERE status='running' AND job_id IN (SELECT id FROM jobs WHERE status!='running')")
            if con.execute("SELECT 1 FROM jobs WHERE status='running'").fetchone():
                return None
            row = con.execute("SELECT j.* FROM jobs j JOIN current_jobs c ON c.job_id=j.id WHERE j.status='queued' AND j.attempts<3 AND j.available_at<=? ORDER BY j.created_at,j.id LIMIT 1", (stamp,)).fetchone()
            if not row:
                return None
            con.execute("UPDATE jobs SET status='running',attempts=attempts+1,owner=?,lease_until=?,updated_at=? WHERE id=?", (owner, stamp+lease_seconds, now(), row["id"]))
            con.execute("UPDATE current_jobs SET status='running',updated_at=? WHERE job_id=?", (now(), row["id"]))
            value = dict(row)
            value.update(status="running", owner=owner, attempts=value["attempts"] + 1, payload=json.loads(value.pop("payload_json")))
            return value

    def heartbeat(self, job_id, owner, lease_seconds=300):
        with closing(self._connect()) as con, con:
            result = con.execute("UPDATE jobs SET lease_until=? WHERE id=? AND owner=? AND status='running'", (time.time()+lease_seconds, job_id, owner))
            return result.rowcount == 1

    def finish(self, job_id, owner, output=None, error=None):
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM jobs WHERE id=? AND owner=? AND status='running'", (job_id, owner)).fetchone()
            if not row:
                return False
            status = "succeeded" if error is None else ("queued" if row["attempts"] < 3 else "failed")
            con.execute("UPDATE jobs SET status=?,output_json=?,error=?,owner=NULL,lease_until=NULL,available_at=?,updated_at=? WHERE id=?",
                        (status, packed(output) if output else None, str(error)[:2000] if error else None,
                         time.time()+60*row["attempts"] if error else 0, now(), job_id))
            con.execute("UPDATE current_jobs SET status=?,reason=?,updated_at=? WHERE job_id=?", (status, str(error or "")[:2000], now(), job_id))
            self._write_ready_index(con)
            return True

    def verify_source(self, payload):
        """Worker-only full-byte hash plus closed-bag and revision checks."""
        source = self._source(payload["session_id"], payload["reference"])
        if source != payload["source"]:
            raise ValueError("source changed after QC; export refused")
        session = self.qc.sources.resolve(source["source_ref"], payload["session_id"])
        result = []
        for item in source["files"]:
            path = session / item["path"]
            h = hashlib.sha256()
            with path.open("rb") as stream:
                if stream.read(8) != MAGIC:
                    raise ValueError("invalid MCAP header")
                stream.seek(-8, 2)
                if stream.read(8) != MAGIC:
                    raise ValueError("source MCAP is not fully closed")
                stream.seek(0)
                while block := stream.read(4 * 1024 * 1024):
                    h.update(block)
            verify_content_digest(path, session, h.hexdigest())
            result.append({**item, "sha256": h.hexdigest()})
        if self._source(payload["session_id"], payload["reference"]) != source:
            raise ValueError("source changed while hashing")
        return result
