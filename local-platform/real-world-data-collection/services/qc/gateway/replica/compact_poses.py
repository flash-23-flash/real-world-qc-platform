"""Fetch compact poses beside CPFS instead of streaming whole MCAP chunks.

Only immutable source-identity-qualified trajectory results are cached here.
The NavArena tag algorithm still runs unchanged on Node2.
"""
from concurrent.futures import Future
import hashlib
import http.client
import json
from pathlib import Path
import threading
import time
from urllib.parse import quote, urlencode
import uuid

from replica_config import CACHE_ROOT, API_PORT, API_HOST
ROOT = CACHE_ROOT / 'poses'
MAX_BYTES = 8 * 1024 * 1024
guard = threading.Lock()
pending = {}
failures = {}


def fetch_poses(session_id, topic, limit):
    conn = http.client.HTTPConnection('127.0.0.1', API_PORT, timeout=85)
    path = '/api/timeline/' + quote(session_id, safe='') + '/trajectory?'
    path += urlencode({'topic': topic, 'limit': limit})
    try:
        conn.request('GET', path, headers={'Host': API_HOST})
        response = conn.getresponse()
        data = response.read(MAX_BYTES + 1)
        if response.status != 200 or len(data) > MAX_BYTES:
            raise RuntimeError('Source pose reader unavailable')
        value = json.loads(data)
        if value.get('topic_id') != topic or not isinstance(value.get('groups'), list):
            raise RuntimeError('Invalid source pose response')
        return value
    finally:
        conn.close()


def trajectory(session_id, identity, topic, limit):
    if not 2 <= limit <= 4000:
        raise ValueError('trajectory limit must be 2..4000')
    # Plot and TAG requests share the same extraction instead of decoding the
    # same MCAP once for 1200 points and again for 2000 points.
    value = _trajectory(session_id, identity, topic, max(2000, limit))
    if limit >= 2000:
        return value
    groups = []
    sampled = value.get('sampled', False)
    for group in value['groups']:
        points = group['points']
        if len(points) > limit:
            points = [points[i * (len(points)-1) // (limit-1)] for i in range(limit)]
            sampled = True
        groups.append(dict(group, points=points))
    return dict(value, groups=groups, sampled=sampled)


def _trajectory(session_id, identity, topic, limit):
    if not 2 <= limit <= 4000:
        raise ValueError('trajectory limit must be 2..4000')
    key = hashlib.sha256(json.dumps(
        ['poses-v1', session_id, identity, topic, limit], sort_keys=True).encode()).hexdigest()
    with guard:
        if failures.get(key, 0) > time.monotonic():
            raise TimeoutError('Pose reader retry pending; retry shortly')
        if key in pending:
            future, owner = pending[key], False
        else:
            future, owner = Future(), True
            pending[key] = future
    if not owner:
        return future.result(timeout=90)
    try:
        path = ROOT / (key + '.json')
        try:
            if path.stat().st_size > MAX_BYTES:
                raise ValueError('Oversized pose cache')
            value = json.loads(path.read_bytes())
            if value.get('topic_id') != topic or not isinstance(value.get('groups'), list):
                raise ValueError('Invalid pose cache')
        except (OSError, ValueError):
            value = fetch_poses(session_id, topic, limit)
            # Partial/failed decodes must remain retryable, never persist them.
            if not value.get('decode_errors') :
                data = json.dumps(value, allow_nan=False, separators=(',', ':')).encode()
                if len(data) <= MAX_BYTES:
                    ROOT.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
                    try:
                        tmp.write_bytes(data)
                        tmp.replace(path)
                    finally:
                        tmp.unlink(missing_ok=True)
        future.set_result(value)
        return value
    except Exception as exc:
        with guard:
            now = time.monotonic()
            for old in list(failures):
                if failures[old] <= now:
                    failures.pop(old, None)
            failures[key] = now + 10
        future.set_exception(exc)
        raise
    finally:
        with guard:
            pending.pop(key, None)
