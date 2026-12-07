"""Bounded read-only trajectory jobs and batched replay images."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import base64
import json
import threading
import time


class ReadJobs:
    def __init__(self, workers=4, capacity=12, retained=64, ttl=300):
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='replay-trajectory')
        self.lock = threading.Lock()
        self.jobs = OrderedDict()
        self.capacity, self.retained, self.ttl = capacity, retained, ttl

    def get(self, key, calculate):
        now = time.monotonic()
        with self.lock:
            for old, (created, future) in list(self.jobs.items()):
                if future.done() and now-created > self.ttl:
                    self.jobs.pop(old)
            item = self.jobs.get(key)
            if item is None:
                if sum(not f.done() for _, f in self.jobs.values()) >= self.capacity:
                    return {'status':'pending','retry_after_s':2,'reason':'轨迹任务排队中，完成后会自动显示'}
                for old, (_, future) in list(self.jobs.items()):
                    if len(self.jobs) < self.retained:break
                    if future.done():self.jobs.pop(old)
                future = self.pool.submit(calculate)
                self.jobs[key] = (now, future)
            else:
                future = item[1]
                self.jobs.move_to_end(key)
        try:
            result = future.result(timeout=0.05)
        except TimeoutError:
            if not future.done():
                return {'status':'pending','retry_after_s':1.5,'reason':'轨迹计算中，完成后会自动显示'}
            result = future.result()  # Propagate a job's own TimeoutError.
        if isinstance(result, dict) and (result.get('status') == 'read_error' or result.get('decode_errors')):
            # Read failures are not immutable trajectory conclusions. In
            # particular, an older follower can have timed out while its
            # shared producer successfully finished seconds later.
            with self.lock:
                current = self.jobs.get(key)
                if current is not None and current[1] is future:
                    self.jobs.pop(key)
        return result



JOBS = ReadJobs()
INDEXED_JOBS = ReadJobs(workers=2, capacity=24)


def trajectory(engine, options):
    engine.verify_pose_source()
    stat = engine.index.stat()
    key = (str(engine.session), str(engine.index), stat.st_size, stat.st_mtime_ns,
           json.dumps(engine.meta['identity'], sort_keys=True), tuple(options))
    auto, whole, start, stop, topic, limit = options
    def calculate():
        if auto == '1':
            if whole == '1':
                from trajectory_precheck import check_engine
                return check_engine(engine)
            from real_trajectory_tags import automatic_tags
            return automatic_tags(engine, start, stop)
        return engine.trajectory(topic, int(limit))
    # Keep materialized reads independent of workers occupied by cold MCAP I/O.
    from pose_review_index import prepared
    jobs=INDEXED_JOBS if prepared(engine,topic,limit,auto=='1') else JOBS
    return jobs.get(key, calculate)


def inline_snapshot(engine, result, known_samples):
    known = set(str(known_samples).split(','))
    images = {}
    total = 0
    for sample in result.get('samples', []):
        if sample.get('status') != 'ok' or not sample.get('image_url'):
            continue
        sid = sample['sample_id']
        if str(sid) in known:continue
        data = engine.image(sid)
        if not data.startswith(b'\xff\xd8') or len(data) > 8*1024*1024:
            raise ValueError('invalid inline JPEG')
        total += len(data)
        if total > 16*1024*1024:break  # Remaining URLs still work individually.
        images[sample['image_url']] = base64.b64encode(data).decode('ascii')
    return dict(result, _node2_images=images)
