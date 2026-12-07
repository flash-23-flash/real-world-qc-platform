"""Bounded local copies of verified EX002 MCAPs for random-access replay."""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

from qc_runtime import OSS_ROOT, OSS_PYTHON, STATE, configured, object_key, oss_bucket
from qc_process_lock import lock_exclusive

SOURCE = OSS_ROOT
STORE = configured('VLN_QC_EX002_CACHE', STATE / 'ex002-replay-cache')
LIMIT = 16 << 30
RESERVE = 12 << 30
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ex002-preview')
_dagger_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='dagger-preview')
_lock = threading.Lock()
_jobs = {}

def stamp(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

def prepare(session):
    if not any(session.is_relative_to(SOURCE / root) for root in ('vln-recordings-ex002', 'dagger-ex002', 'dagger-ex001')):
        return None
    with _lock:
        prior = _jobs.get(session)
        if prior and not prior.done():
            return prior
        for key in list(_jobs):
            if _jobs[key].done():
                del _jobs[key]
        if len(_jobs) >= 8:
            return None
        pool = _dagger_pool if session.is_relative_to(SOURCE/'dagger-ex001') else _pool
        task = pool.submit(_copy, session)
        _jobs[session] = task
        return task

def _copy(session):
    store = STORE.with_name('dagger-ex001-replay-cache') if session.is_relative_to(SOURCE/'dagger-ex001') else STORE
    result = {}
    try:
        manifest = json.loads((session/'manifest.json').read_bytes())
        if manifest['episode_id'] != session.name:
            return result
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (store/'writer.lock').open('a+b') as guard:
            lock_exclusive(guard)
            for partial in store.glob('pending-*'):
                partial.unlink()
            for entry in manifest['files']:
                rel = Path(entry['path'])
                if rel.parent != Path('raw/bag') or rel.suffix != '.mcap':
                    continue
                source = session / rel
                if source.resolve() != source:
                    continue
                sig = stamp(source)
                size, digest = entry['bytes'], entry['sha256']
                if sig[2] != size or not 0 < size <= LIMIT or not re.fullmatch('[0-9a-f]{64}', digest):
                    continue
                dest = store / (digest+'.mcap')
                if not dest.is_file():
                    existing = sorted(store.glob('*.mcap'), key=lambda p:p.stat().st_mtime)
                    used = sum(p.stat().st_size for p in existing)
                    while existing and (used+size > LIMIT or shutil.disk_usage(store).free-size < RESERVE):
                        victim = existing.pop(0)
                        used -= victim.stat().st_size
                        victim.unlink()
                    if shutil.disk_usage(store).free-size < RESERVE:
                        continue
                    h = hashlib.sha256()
                    out = tempfile.NamedTemporaryFile(dir=store, prefix='pending-', delete=False)
                    tmp = Path(out.name)
                    try:
                        with out:
                            if source.is_relative_to(SOURCE) and (os.environ.get('VLN_QC_OSS_CREDENTIALS_FILE') or os.environ.get('OSS_ACCESS_KEY_ID')):
                                subprocess.run([OSS_PYTHON, __file__, str(source)],
                                               stdout=out, check=True, timeout=120)
                                out.seek(0)
                                for chunk in iter(lambda: out.read(4 << 20), b''):
                                    h.update(chunk)
                            else:
                                with source.open('rb') as src:
                                    for chunk in iter(lambda: src.read(4 << 20), b''):
                                        h.update(chunk)
                                        out.write(chunk)
                            if h.hexdigest() != digest or out.tell() != size or stamp(source) != sig:
                                continue
                            out.flush()
                            os.fsync(out.fileno())
                        os.replace(tmp,dest)
                    finally:
                        tmp.unlink(missing_ok=True)
                if dest.stat().st_size == size:
                    os.utime(dest,None)
                    result[source] = (sig,dest)
    except (OSError,KeyError,ValueError,subprocess.SubprocessError) as exc:
        logging.getLogger(__name__).warning('EX002 preview cache skipped %s: %s',session.name,exc)
    return result

def open_cached(task, path):
    if task is None or not task.done():
        return None
    entry = task.result().get(path)
    if entry and stamp(path) == entry[0]:
        try:
            return entry[1].open('rb')
        except FileNotFoundError:
            pass
    return None

if __name__ == '__main__':
    import sys
    path = Path(sys.argv[1])
    rel = path.resolve().relative_to(SOURCE)
    if (len(rel.parts)<5 or rel.parts[:2] not in {('dagger-ex001','raw'),('dagger-ex002','raw'),('vln-recordings-ex002','raw')}
            or path.suffix!='.mcap' or rel.parts[-3:-1]!=('raw','bag')):
        raise ValueError('Expected an indexed robot recording')
    bucket = oss_bucket()
    key = object_key(rel)
    info = bucket.head_object(key)
    part = 16 << 20
    def fetch(start):
        stop = min(start + part, info.content_length)
        obj = bucket.get_object(key, byte_range=(start, stop - 1), headers={'If-Match': info.etag})
        pos = start
        for chunk in iter(lambda: obj.read(1 << 20), b''):
            if pos + len(chunk) > stop or os.pwrite(1, chunk, pos) != len(chunk):
                raise IOError('invalid ranged write')
            pos += len(chunk)
        if pos != stop:
            raise IOError('incomplete ranged read')
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch, range(0, info.content_length, part)))
