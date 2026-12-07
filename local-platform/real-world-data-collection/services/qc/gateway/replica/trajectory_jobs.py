"""Bounded, shared TAG jobs; load compact poses without downloading replay indexes."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import http.client
from replica_config import API_PORT, API_HOST
import json
import math
import threading
import time
from urllib.parse import quote


class CompactEngine:
    def __init__(self, sid):
        from remote_replay import INVENTORY
        from compact_poses import trajectory
        self.sid = sid
        _, rows = INVENTORY.get(sid)
        row = next((r for r in rows if r['group'] == 'index'), None)
        if row is None:
            raise RuntimeError('Replay index not ready')
        self.identity = f"{row['id']}-{row['size']}-{row['mtime_ns']}.sqlite3"
        self.read_trajectory = trajectory
        conn = http.client.HTTPConnection('127.0.0.1', API_PORT, timeout=20)
        try:
            conn.request('GET', '/api/timeline/' + quote(sid, safe=''), headers={'Host':API_HOST})
            response = conn.getresponse()
            raw = response.read(2 * 1024 * 1024 + 1)
            if response.status != 200 or len(raw) > 2 * 1024 * 1024:
                raise RuntimeError('Recording metadata unavailable')
            self.metadata = json.loads(raw)
            self.duration = float(self.metadata['duration_s'])
        finally:
            conn.close()

    def info(self):
        return self.metadata

    def trajectory(self, topic, limit):
        return self.read_trajectory(self.sid, self.identity, topic, limit)


def compute(sid, start, stop):
    from real_trajectory_tags import automatic_tags
    return automatic_tags(CompactEngine(sid), start, stop)


class TagJobs:
    def __init__(self, calculate=compute, workers=4, capacity=16, ttl=60):
        self.calculate = calculate
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='trajectory-tags')
        self.capacity, self.ttl = capacity, ttl
        self.lock = threading.Lock()
        self.jobs = OrderedDict()

    def _run(self, key):
        try:
            value = self.calculate(*key)
        except ValueError as exc:
            value = {'status':'invalid_segment', 'tags':{}, 'reason':str(exc)}
        except Exception as exc:
            print('TAG_READ_RETRY', key[0], type(exc).__name__, flush=True)
            value = {'status':'read_error', 'tags':{}, 'reason':'轨迹暂时读取失败，请点击重试；尚不能据此判断录制数据有问题。'}
        return time.monotonic(), value

    def get(self, sid, start, stop, wait=0.8):
        start, stop = float(start), float(stop)
        if not all(math.isfinite(v) for v in (start, stop)) or start < 0 or stop <= start:
            return {'status':'invalid_segment', 'tags':{}, 'reason':'请先填写有效的任务起止时间。'}
        key = (sid, start, stop)
        with self.lock:
            for old, f in list(self.jobs.items()):
                if f.done():
                    at, v = f.result()
                    ttl = 5 if v['status'] == 'read_error' else self.ttl
                    if time.monotonic() - at > ttl:
                        del self.jobs[old]
            future = self.jobs.get(key)
            if future is None:
                if sum(not f.done() for f in self.jobs.values()) >= self.capacity:
                    return {'status':'pending', 'tags':{}, 'reason':'轨迹读取排队中', 'retry_after_ms':1000}
                future = self.pool.submit(self._run, key)
                self.jobs[key] = future
            self.jobs.move_to_end(key)
            for old in list(self.jobs):
                if len(self.jobs) <= 256:
                    break
                if self.jobs[old].done():
                    del self.jobs[old]
        try:
            return future.result(timeout=wait)[1]
        except TimeoutError:
            return {'status':'pending', 'tags':{}, 'reason':'正在读取轨迹', 'retry_after_ms':1000}


JOBS = TagJobs()
from trajectory_precheck import compute_whole
WHOLE_JOBS = TagJobs(compute_whole, workers=2)


def warm_recent():
    """Prepare small pose caches ahead of reviewers; foreground jobs take priority."""
    from datetime import datetime, timedelta, timezone
    from remote_replay import INVENTORY
    seen = {}
    def warm(sid):
        for foreground in (JOBS, WHOLE_JOBS):
            with foreground.lock:
                if any(not f.done() for f in foreground.jobs.values()):
                    return
        try:
            _, rows = INVENTORY.get(sid)
            row = next((r for r in rows if r['group'] == 'index'), None)
            if row is None:
                return
            identity = (row['id'], row['size'], row['mtime_ns'])
            if seen.get(sid) == identity:
                return
            e = CompactEngine(sid)
            for topic in e.info()['topics']:
                if topic.get('message_count',1)>0 and topic['kind'] == 'pose' and topic['topic'].rstrip('/').split('/')[-1] in {'odom','tracked_pose'}:
                    result = e.trajectory(topic['id'], 2000)
                    if result.get('decode_errors'):
                        return
            seen[sid] = identity
            print('TAG_WARM_READY', sid, flush=True)
        except Exception as exc:
            print('TAG_WARM_RETRY', sid, type(exc).__name__, flush=True)
    time.sleep(5)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='pose-warm') as pool:
        while True:
            try:
                conn = http.client.HTTPConnection('127.0.0.1',API_PORT,timeout=20)
                try:
                    conn.request('GET','/api/timeline/sessions',headers={'Host':API_HOST})
                    response=conn.getresponse();raw=response.read(8*1024*1024+1)
                    if response.status!=200 or len(raw)>8*1024*1024:
                        raise RuntimeError('Catalog unavailable')
                    rows=json.loads(raw)['sessions']
                finally:conn.close()
                cutoff=(datetime.now(timezone(timedelta(hours=8)))-timedelta(days=2)).date().isoformat()
                rows=sorted((r for r in rows if r.get('status')=='ready' and (r.get('recorded_date','')>=cutoff or r.get('qc_status') in {'needs_review','draft'})),key=lambda r:(r.get('qc_status') in {'needs_review','draft'},r.get('started_at','')),reverse=True)
                def changed(row):
                    _, files=INVENTORY.get(row['id'])
                    index=next((f for f in files if f['group']=='index'),None)
                    return index is not None and seen.get(row['id'])!=(index['id'],index['size'],index['mtime_ns'])
                rows=[r for r in rows if changed(r)][:40]
                list(pool.map(warm,[r['id'] for r in rows]))
                print('TAG_WARM_PASS',len(rows),len(seen),flush=True)
            except Exception as exc:
                print('TAG_WARM_CATALOG_RETRY',type(exc).__name__,flush=True)
            time.sleep(20)
