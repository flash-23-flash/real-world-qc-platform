"""Small immutable trajectory cache on local disk; coalesce duplicate readers."""
from concurrent.futures import Future
import hashlib,json,threading,uuid,time
from pathlib import Path

from qc_runtime import STATE, configured

ROOT = configured('VLN_QC_TRAJECTORY_CACHE', STATE / 'trajectory-cache')
guard=threading.Lock()
pending={}

def cached(engine, topic, limit, calculate):
    stat=engine.index.stat()
    key=hashlib.sha256(json.dumps(['poses-v1',str(engine.session),str(engine.index),
        stat.st_size,stat.st_mtime_ns,engine.meta['identity'],topic,limit],sort_keys=True).encode()).hexdigest()
    with guard:
        owner=key not in pending
        if owner:pending[key]=Future()
        future=pending[key]
    # The producer already runs in a bounded background job. A follower must
    # observe the producer's actual outcome, not turn a merely slow (>90s)
    # valid read into a synthetic QC read_error while the producer continues.
    if not owner:return future.result()
    try:
        path=ROOT/(key+'.json')
        try:
            if path.stat().st_size>8*1024*1024:raise ValueError('oversized cache')
            value=json.loads(path.read_bytes())
            if value.get('topic_id')!=topic or not isinstance(value.get('groups'),list) or value.get('decode_errors'):
                raise ValueError('invalid cache')
        except (OSError,ValueError):
            started=time.monotonic()
            value=calculate(topic,limit)
            print('POSE_EXTRACT',engine.session.name,topic,round(time.monotonic()-started,3),value.get('decode_errors'),flush=True)
            if not value.get('decode_errors'):
                try:
                    raw=json.dumps(value,allow_nan=False,separators=(',',':')).encode()
                    if len(raw)<=8*1024*1024:
                        ROOT.mkdir(parents=True,exist_ok=True)
                        tmp=path.with_suffix('.'+uuid.uuid4().hex+'.tmp')
                        try:tmp.write_bytes(raw);tmp.replace(path)
                        finally:tmp.unlink(missing_ok=True)
                except OSError:
                    pass # Cache failure never changes the computed result.
        future.set_result(value)
        return value
    except Exception as exc:
        future.set_exception(exc)
        raise
    finally:
        with guard:pending.pop(key,None)
