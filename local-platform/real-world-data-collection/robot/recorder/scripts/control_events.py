"""Read-only control ownership evidence; never infer takeover from velocity."""
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path

SCHEMA = 'vln-control-audit-1'
EVENTS = {'keyboard_takeover_started', 'keyboard_takeover_released',
          'keyboard_override_started', 'keyboard_override_released',
          'teleop_command', 'client_started', 'client_stopped'}
FIELDS = {'timestamp', 'utc', 'event', 'owner', 'model_mode', 'model_pid',
          'mode', 'pid', 'linear', 'angular', 'moving', 'bridge_pid', 'model_steps'}


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def capture(log_dir, started_at, ended_at, robot_id, run_id):
    start = datetime.fromisoformat(started_at.replace('Z', '+00:00')).timestamp()
    end = datetime.fromisoformat(ended_at.replace('Z', '+00:00')).timestamp()
    if not (0 <= end - start <= 3 * 86400):
        raise ValueError('invalid recording time window')
    result = {'schema_version': SCHEMA, 'robot_id': robot_id, 'run_id': run_id,
              'window_epoch_s': [start, end], 'events': [], 'sources': [],
              'status': 'unavailable', 'invalid_rows': 0, 'truncated': False}
    root = Path(log_dir)
    if not root.is_dir():
        result['reason'] = 'control_audit_directory_unavailable'
        return result
    # Daily dashboard audit is authoritative for requests; client log corroborates
    # application of the flag. Only copy whitelisted fields from matched rows.
    days = {datetime.fromtimestamp(t, timezone.utc).strftime('%Y%m%d')
            for t in range(int(start) - 86400, int(end) + 86401, 86400)}
    candidates = sorted((p for p in root.iterdir() if p.name.endswith('.jsonl') and
                        any(day in p.name for day in days) and
                        p.name.startswith(('dashboard_audit_', 'client_navigate_'))),
                        key=lambda p: (not p.name.startswith('dashboard_audit_'), p.name))
    budget = 64 * 1024 * 1024
    for p in candidates[:512]:
        if p.is_symlink() or not p.is_file() or p.stat().st_mtime < start:
            continue
        if p.name.startswith('client_navigate_'):
            try:
                created = datetime.strptime(p.stem[len('client_navigate_'):], '%Y%m%d_%H%M%S').replace(tzinfo=timezone.utc).timestamp()
                if created > end:
                    continue
            except ValueError:
                continue
        size = p.stat().st_size
        if size > min(budget, 32 * 1024 * 1024):
            result['truncated'] = True
            continue
        # Freeze the current prefix so active log appenders cannot grow the read.
        with p.open('rb') as f:
            raw = f.read(size)
        budget -= len(raw)
        digest = hashlib.sha256(raw).hexdigest()
        matched = []
        for number, line in enumerate(raw.splitlines(), 1):
            if len(line) > 1024 * 1024:
                result['invalid_rows'] += 1
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError('not an object')
                stamp = row.get('timestamp')
                if row.get('event') not in EVENTS or not finite(stamp) or not start <= stamp <= end:
                    continue
                expected = ('keyboard_takeover_', 'teleop_command', 'client_') if p.name.startswith('dashboard_audit_') else ('keyboard_override_',)
                if not row['event'].startswith(expected):
                    continue
                kept = {k: row[k] for k in FIELDS if k in row}
                kept.update(source_file=p.name, source_line=number, source_sha256=digest)
                matched.append(kept)
            except (ValueError, TypeError, UnicodeDecodeError):
                result['invalid_rows'] += 1
        if matched:
            result['events'].extend(matched)
            result['sources'].append({'file': p.name, 'snapshot_bytes': len(raw), 'sha256': digest})
    result['truncated'] |= len(candidates) > 512
    result['events'].sort(key=lambda e: (e['timestamp'], e['source_file'], e['source_line']))
    if len(result['events']) > 10000:
        result['events'] = result['events'][:10000]
        result['truncated'] = True
    result['status'] = 'partial' if result['truncated'] or result['invalid_rows'] else 'captured'
    return result


def analyze(audit, zero_ns, duration_s):
    result = {'schema_version': 'vln-control-timeline-1', 'events': [], 'manual_intervals': [],
              'evidence_status': 'unavailable', 'clock': 'wall_clock_aligned_to_bag_log_time',
              'note': '未找到可验证的接管标志；不能据此判定全程自主。'}
    if not isinstance(audit, dict) or audit.get('schema_version') != SCHEMA:
        return result
    result['evidence_status'] = audit.get('status', 'unavailable')
    rows = audit.get('events', [])
    if not isinstance(rows, list) or len(rows) > 10000:
        return result
    active = None
    waiting_motion = False
    seen = set()
    for row in sorted((r for r in rows if isinstance(r, dict) and finite(r.get('timestamp'))), key=lambda r: r['timestamp']):
        name = row.get('event')
        source = row.get('source_file', '')
        if not isinstance(source, str):
            continue
        if name in {'keyboard_takeover_started', 'keyboard_takeover_released', 'teleop_command'} and not source.startswith('dashboard_audit_'):
            continue
        if name in {'keyboard_override_started', 'keyboard_override_released'} and not source.startswith('client_navigate_'):
            continue
        t = float(Decimal(str(row['timestamp'])) - Decimal(zero_ns) / Decimal(10**9))
        if not 0 <= t <= duration_s:
            continue
        identity = (name, row['timestamp'])
        if identity in seen:
            continue
        seen.add(identity)
        label = None
        if name == 'keyboard_takeover_started' and row.get('owner') == 'keyboard':
            if active is None:
                active = t
                waiting_motion = True
            label = '人工接管请求'
        elif name == 'keyboard_takeover_released' and row.get('owner') == 'model':
            if active is not None:
                result['manual_intervals'].append({'start': active, 'end': t, 'closed': True})
            active, waiting_motion = None, False
            label = '归还模型控制权'
        elif name == 'keyboard_override_started':
            label = '客户端确认接管'
        elif name == 'keyboard_override_released':
            label = '客户端确认归还'
        elif name == 'teleop_command' and waiting_motion and row.get('moving') is True:
            if any(finite(row.get(k)) and abs(row[k]) > 0 for k in ('linear', 'angular')):
                label = '首条人工运动指令'
                waiting_motion = False
        if label:
            result['events'].append({'t': t, 'kind': name, 'label': label, 'timestamp': row['timestamp'],
                                     'source_file': source, 'source_line': row.get('source_line'),
                                     'evidence': 'explicit_control_log'})
    if active is not None:
        result['manual_intervals'].append({'start': active, 'end': duration_s, 'closed': False})
    if result['events']:
        result['note'] = '依据控制程序日志，按同机系统时间对齐录包；请求、客户端确认和运动指令分别标记，不等同于机器人实际运动时刻。'
    if audit.get('truncated') or audit.get('invalid_rows'):
        result['note'] += ' 日志不完整，可能遗漏切换。'
    return result


def for_session(session, zero_ns, duration_s, supplemental_root=None):
    session = Path(session)
    raw = (session / 'episode.json').read_bytes()
    episode = json.loads(raw)
    audit = episode.get('control_audit')
    source = 'recording_metadata'
    if audit is None and supplemental_root is not None:
        p = Path(supplemental_root) / (session.name + '.json')
        if p.is_file() and not p.is_symlink() and p.stat().st_size <= 4 * 1024 * 1024:
            extra = json.loads(p.read_text(encoding='utf-8'))
            # A supplement can never silently attach to a different recording.
            if (extra.get('episode_sha256') == hashlib.sha256(raw).hexdigest() and
                    extra.get('session_path') == str(session.resolve())):
                audit = extra.get('control_audit')
                source = 'supplemental_control_logs'
    if isinstance(audit, dict) and (audit.get('run_id') != session.name or audit.get('robot_id') != episode.get('robot_id')):
        audit = None
    result = analyze(audit, zero_ns, duration_s)
    result['source'] = source
    return result
