"""Local-only conversion liveness for dashboards; never reads output storage."""
from __future__ import annotations
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

SCHEMA = "qc-conversion-status/1"
from qc_runtime import STORE

DEFAULT_PATH = STORE / 'conversion_status.json'


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def failure_category(error):
    text = str(error or '').lower()
    if any(x in text for x in ('no space left', 'disk quota', '[errno 28]', '[errno 122]')):
        return 'storage_unavailable'
    if 'synchronization gates' in text or 'synchronization_gate' in text:
        return 'synchronization_quality'
    if any(x in text for x in ('camera_info', 'camerainfo', 'intrinsic', '相机内参')):
        return 'camera_calibration'
    if any(x in text for x in ('unicodedecodeerror', 'unsupported ros', 'deserialize')):
        return 'source_decode'
    if any(x in text for x in ('dynamic tf', 'dynamic_tf', 'tf path')):
        return 'tf_calibration'
    return 'other'


def queue_snapshot(root):
    db = Path(root) / 'workflow.sqlite3'
    with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as con:
        counts = dict(con.execute('SELECT status,count(*) FROM current_jobs GROUP BY status'))
        failures = Counter(failure_category(r[0]) for r in con.execute(
            "SELECT COALESCE(j.error,c.reason) FROM current_jobs c LEFT JOIN jobs j ON j.id=c.job_id WHERE c.status='failed'"))
        latest = con.execute("SELECT max(j.updated_at) FROM current_jobs c JOIN jobs j ON j.id=c.job_id WHERE c.status='succeeded'").fetchone()[0]
    return {'counts': counts, 'pending': counts.get('queued', 0), 'running': counts.get('running', 0),
            'succeeded': counts.get('succeeded', 0), 'failed': counts.get('failed', 0),
            'last_completed_at': latest, 'failure_categories': dict(failures)}


def snapshot(path=None):
    """Safe to call from an HTTP request: one small local JSON file only."""
    try:
        data = json.loads(Path(path or DEFAULT_PATH).read_text(encoding='utf-8'))
        if data.get('schema') != SCHEMA:
            raise ValueError('unsupported conversion status')
        age = time.time() - datetime.fromisoformat(data['heartbeat']).timestamp()
        live = 0 <= age < 120 and data.get('state') == 'running'
        return {**data, 'worker_live': live, 'heartbeat_age_s': round(max(0, age), 1)}
    except (OSError, ValueError, KeyError, TypeError):
        return {'schema': SCHEMA, 'worker_live': False, 'state': 'unavailable', 'counts': {}}


class ConversionHeartbeat:
    def __init__(self, root, poll_seconds):
        self.root = Path(root)
        self.path = self.root / 'conversion_status.json'
        self.data = {'schema': SCHEMA, 'pid': os.getpid(), 'state': 'running', 'phase': 'starting',
                     'started_at': utcnow(), 'poll_seconds': poll_seconds, 'current_session': None,
                     'current_job_id': None, 'last_scan_at': None, 'error': None}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True, name='conversion-heartbeat')

    def update(self, **fields):
        with self.lock:
            self.data.update(fields)

    def _write(self):
        with self.lock:
            data = {**self.data, 'heartbeat': utcnow(), 'updated_at': utcnow()}
        try:
            data.update(queue_snapshot(self.root))
        except (OSError, sqlite3.Error) as exc:
            data['queue_read_error'] = str(exc)[:250]
        tmp = self.path.with_name(self.path.name + '.tmp-' + str(os.getpid()))
        tmp.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding='utf-8')
        tmp.replace(self.path)

    def _loop(self):
        while not self.stop.is_set():
            try:
                self._write()
            except (OSError, ValueError) as exc:
                print(json.dumps({'event': 'conversion_heartbeat_error', 'error': str(exc)[:250]}), flush=True)
            self.stop.wait(5)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(timeout=4)
        self.update(state='stopped', phase='stopped', current_session=None, current_job_id=None)
        try:
            self._write()
        except OSError:
            pass
