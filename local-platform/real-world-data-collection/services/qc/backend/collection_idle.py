"""Collection downtime sidecar: bounded intervals, revision checks and audit history."""
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import uuid
from urllib.parse import parse_qs, urlsplit

TZ = timezone(timedelta(hours=8))
REASONS = {'machine': '机器故障', 'network': '网络波动', 'battery': '充电 / 换电',
           'setup': '场地 / 任务准备', 'maintenance': '维护 / 调试', 'break': '人员休息',
           'algorithm_test': '算法测试', 'demo': '展示演示', 'staffing': '人员安排',
           'other': '其他原因'}


class IdleConflict(ValueError):
    pass


def text(value, label, limit, required=True):
    if not isinstance(value, str) or len(value) > limit or '\x00' in value:
        raise ValueError(f'{label}格式不正确或超过 {limit} 字')
    value = value.strip()
    if required and not value:
        raise ValueError(f'请填写{label}')
    return value


def timestamp(value):
    value = text(value, '时间', 40)
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError()
        return int(stamp.timestamp())
    except (ValueError, OverflowError, OSError):
        raise ValueError('时间必须包含时区，请刷新页面后重试') from None


def iso(seconds):
    return datetime.fromtimestamp(seconds, TZ).isoformat()


def date_bounds(start, end):
    try:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
        if a > b or (b-a).days > 366:
            raise ValueError()
        return (int(datetime.combine(a, time(), TZ).timestamp()),
                int(datetime.combine(b+timedelta(days=1), time(), TZ).timestamp()))
    except (ValueError, OverflowError, TypeError):
        raise ValueError('请选择有效的日期范围，最多查询一年') from None


class IdleStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS idle_intervals (
                    id TEXT PRIMARY KEY, robot_id TEXT NOT NULL, start_s INTEGER NOT NULL,
                    end_s INTEGER NOT NULL, reason TEXT NOT NULL, detail TEXT NOT NULL,
                    created_by TEXT NOT NULL, updated_by TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    version INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS idle_time ON idle_intervals(robot_id,start_s,end_s);
                CREATE TABLE IF NOT EXISTS idle_events (
                    seq INTEGER PRIMARY KEY, entry_id TEXT NOT NULL, action TEXT NOT NULL,
                    actor TEXT NOT NULL, at TEXT NOT NULL, before_json TEXT, after_json TEXT NOT NULL);
            ''')

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=10000')
        return db

    @staticmethod
    def public(row, lo=None, hi=None):
        row = dict(row)
        a, b = row.pop('start_s'), row.pop('end_s')
        row.update(start_at=iso(a), end_at=iso(b), duration_s=b-a,
                   reason_label=REASONS[row['reason']])
        if lo is not None:
            row['visible_duration_s'] = max(0, min(b, hi)-max(a, lo))
        return row

    def list(self, start, end, robot=''):
        lo, hi = date_bounds(start, end)
        if robot and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', robot):
            raise ValueError('机器人编号格式不正确')
        with closing(self.connect()) as db:
            rows = db.execute('''SELECT * FROM idle_intervals WHERE deleted=0 AND start_s<?
                AND end_s>? AND (?='' OR robot_id=?) ORDER BY start_s,robot_id,id LIMIT 10001''',
                (hi,lo,robot,robot)).fetchall()
            robots = [r[0] for r in db.execute('SELECT DISTINCT robot_id FROM idle_intervals WHERE deleted=0 ORDER BY robot_id')]
        if len(rows) > 10000:
            raise ValueError('记录较多，请缩小日期范围')
        records = [self.public(r,lo,hi) for r in rows]
        summary = {key: {'reason': key, 'label': label, 'duration_s': 0, 'count': 0}
                   for key,label in REASONS.items()}
        for row in records:
            summary[row['reason']]['duration_s'] += row['visible_duration_s']
            summary[row['reason']]['count'] += 1
        return {'records': records, 'robots': robots, 'reasons': REASONS,
                'start': start, 'end': end, 'timezone': 'Asia/Shanghai',
                'summary': {'count': len(records), 'duration_s': sum(r['visible_duration_s'] for r in records),
                            'by_reason': list(summary.values())}}

    def save(self, body, delete=False):
        if not isinstance(body, dict):
            raise ValueError('提交内容必须为 JSON 对象')
        actor = text(body.get('actor'), '填报人', 80)
        identifier = text(body.get('id'), '记录编号', 36)
        try:
            if str(uuid.UUID(identifier)) != identifier:
                raise ValueError()
        except ValueError:
            raise ValueError('记录编号无效，请刷新后重试') from None
        version = body.get('expected_version')
        if type(version) is not int or version < 0:
            raise ValueError('记录版本无效，请刷新后重试')
        values = None
        if not delete:
            robot = text(body.get('robot_id'), '机器人编号', 80)
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}', robot):
                raise ValueError('机器人编号仅支持字母、数字、下划线、点和短横线')
            start, end = timestamp(body.get('start_at')), timestamp(body.get('end_at'))
            if not 0 < end-start <= 31*86400:
                raise ValueError('结束时间须晚于开始时间，单条记录最多 31 天')
            if start < 946656000 or end > int(datetime.now(TZ).timestamp())+120:
                raise ValueError('请填写已经发生的空闲时段')
            reason = body.get('reason')
            if reason not in REASONS:
                raise ValueError('请选择空闲原因')
            detail = text(body.get('detail', ''), '原因说明', 2000, required=reason=='other')
            values = dict(robot_id=robot,start_s=start,end_s=end,reason=reason,detail=detail)
        now = datetime.now(TZ).isoformat()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT * FROM idle_intervals WHERE id=?',(identifier,)).fetchone()
            old = dict(previous) if previous else None
            # Retrying a create after a dropped response cannot duplicate it.
            if (not delete and version==0 and old and not old['deleted'] and old['version']==1
                    and old['created_by']==actor and all(old[k]==v for k,v in values.items())):
                return self.public(old)
            if (old and (old['deleted'] or old['version']!=version)) or (not old and version!=0):
                raise IdleConflict('记录已被其他人修改或删除，请刷新后再操作')
            if delete:
                if not old:
                    raise KeyError('记录不存在')
                row = dict(old,deleted=1,version=version+1,updated_by=actor,updated_at=now)
            else:
                overlap = db.execute('''SELECT id FROM idle_intervals WHERE deleted=0 AND robot_id=?
                    AND id<>? AND start_s<? AND end_s>? LIMIT 1''',(robot,identifier,end,start)).fetchone()
                if overlap:
                    raise IdleConflict('这台机器已有重叠的空闲记录，请修改已有记录或调整时间，避免重复统计')
                row = dict(id=identifier, **values, created_by=old['created_by'] if old else actor,
                           updated_by=actor,created_at=old['created_at'] if old else now,
                           updated_at=now,version=version+1,deleted=0)
            db.execute('''INSERT INTO idle_intervals VALUES (:id,:robot_id,:start_s,:end_s,:reason,
                :detail,:created_by,:updated_by,:created_at,:updated_at,:version,:deleted)
                ON CONFLICT(id) DO UPDATE SET robot_id=excluded.robot_id,start_s=excluded.start_s,
                end_s=excluded.end_s,reason=excluded.reason,detail=excluded.detail,
                updated_by=excluded.updated_by,updated_at=excluded.updated_at,
                version=excluded.version,deleted=excluded.deleted''',row)
            db.execute('INSERT INTO idle_events(entry_id,action,actor,at,before_json,after_json) VALUES (?,?,?,?,?,?)',
                       (identifier,'delete' if delete else 'update' if old else 'create',actor,now,
                        json.dumps(old,ensure_ascii=False) if old else None,json.dumps(row,ensure_ascii=False)))
        return self.public(row)


def handle_request(handler, method):
    """A narrowly scoped API using the platform's host/origin guard and a separate token."""
    parsed = urlsplit(handler.path)
    if parsed.path not in {'/api/qc/idle', '/api/qc/idle/delete'}:
        return False
    handler.close_connection = True
    try:
        if not handler.trusted_host():
            handler.send_json({'error':'localhost Host required'},403)
            return True
        token = hashlib.sha256(('collection-idle:'+handler.server.annotation_token).encode()).hexdigest()
        store = handler.server.catalog.idle_store
        if method == 'GET' and parsed.path == '/api/qc/idle':
            query = parse_qs(parsed.query,keep_blank_values=True)
            if any(len(v)!=1 for v in query.values()):
                raise ValueError('查询参数不能重复')
            today = datetime.now(TZ).date().isoformat()
            start = query.get('start',query.get('date',[today]))[0]
            end = query.get('end',[start])[0]
            result = store.list(start,end,query.get('robot_id',[''])[0])
            result['csrf_token'] = token
            handler.send_json(result)
        elif method == 'POST':
            headers = handler.headers
            tokens = headers.get_all('X-Annotation-Token',[])
            if (headers.get_all('Origin',[]) != ['http://'+headers['Host']]
                    or headers.get('Sec-Fetch-Site','same-origin') not in {'same-origin','none'}
                    or len(tokens)!=1 or not secrets.compare_digest(tokens[0],token)):
                handler.send_json({'error':'请求凭据已失效，请刷新页面后重试'},403)
                return True
            if headers.get_all('Content-Type',[]) != ['application/json']:
                handler.send_json({'error':'application/json required'},415)
                return True
            lengths=headers.get_all('Content-Length',[])
            if len(lengths)!=1 or not lengths[0].isdigit() or headers.get('Transfer-Encoding') or headers.get('Expect'):
                handler.send_json({'error':'single Content-Length required'},411)
                return True
            length=int(lengths[0])
            if not 0<length<=16384:
                handler.send_json({'error':'登记内容过大'},413)
                return True
            handler.connection.settimeout(10)
            raw=handler.rfile.read(length)
            if len(raw)!=length:
                raise ValueError('提交内容不完整')
            row=store.save(json.loads(raw),delete=parsed.path.endswith('/delete'))
            handler.send_json({'record':row})
        else:
            handler.send_json({'error':'method not allowed'},405)
    except IdleConflict as exc:
        handler.send_json({'error':str(exc)},409)
    except KeyError as exc:
        handler.send_json({'error':str(exc)},404)
    except (ValueError,TypeError,UnicodeError) as exc:
        handler.send_json({'error':str(exc)},400)
    except sqlite3.Error:
        handler.send_json({'error':'记录暂时无法保存，请稍后重试'},503)
    return True
