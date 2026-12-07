"""CPU-only, durable PointNav backfill; watches the converter's published manifest."""
from __future__ import annotations
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import errno
import fcntl
import os
from pathlib import Path
import signal
import time
import traceback
import uuid
from qc_pointnav_labels import atomic_json, now, read_json, recipe, process_scene

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routes import BASE, CATEGORIES, OUTPUT, WORK
from qc_runtime import OSS_PUBLICATION, POINTNAV

DEFAULT_ROOT = str(OUTPUT)
DEFAULT_STATE = str(POINTNAV)
LEGACY_ROOT = os.environ.get("VLN_QC_POINTNAV_LEGACY_ROOT")

TRANSIENT_ERRNOS={errno.EIO,errno.ESTALE,errno.ETIMEDOUT,errno.ECONNRESET,errno.EAGAIN}

def output_writable(root):
    """Probe only the configured output directory; never remove existing data."""
    path=Path(root)/('.pointnav-write-probe-'+uuid.uuid4().hex)
    try:
        with path.open('xb') as stream:
            stream.write(b'pointnav-recovery\n');stream.flush();os.fsync(stream.fileno())
    finally:
        if path.exists():path.unlink()

def retry_transient(row,result,clock):
    row.update(result)
    if result.get('transient_io') and row.get('attempts',1)<5:
        row.update(state='queued',retry_at=clock+min(1800,30*2**row.get('attempts',1)))

def discover(root):
    root=Path(root).resolve();items={}
    allowed=[root]
    if LEGACY_ROOT and root==Path(DEFAULT_ROOT):allowed.append(Path(LEGACY_ROOT).resolve())
    catalog = root/'ready.json'
    if root==Path(DEFAULT_ROOT) and OSS_PUBLICATION:
        allowed.extend(BASE/c for c in CATEGORIES)
        catalog = WORK / "combined.json"
    for recording in read_json(catalog)['recordings']:
        for dataset in recording.get('datasets',[]):
            if dataset.get('task_type')!='PointNav':continue
            path=Path(dataset['path']).resolve()
            storage=next((r for r in allowed if path.is_relative_to(r/'PointNav')),None)
            if storage is None:raise ValueError('Published PointNav path outside registered roots')
            key=str(path)
            items[key]={'storage_root':str(storage),'source':key,'job_id':recording['job_id'],'session_id':recording['session_id'],
                        'segment_id':dataset['segment_id'],'frame_count':dataset.get('frame_count',0),
                        'recording_date':dataset.get('recording_date',''),'robot_id':dataset.get('robot_id','')}
    return items

def run_item(item):
    started=time.monotonic()
    try:
        if Path(item['source']).is_relative_to(BASE):
            from remote_labels import process
            report=process(item,process_scene)
        else:
            report=process_scene(item['source'],item['job_id'])
        return {'state':'completed','output':report['output'],'frames':report['frames'],
                'usable_visible':report['usable_visible'],'usable_fallback':report['usable_fallback'],
                'coverage':report['coverage'],'finished_at':now(),'elapsed_s':round(time.monotonic()-started,3)}
    except Exception as exc:
        return {'state':'failed','error':f'{type(exc).__name__}: {exc}'[:800],
                'storage_full':isinstance(exc,OSError) and exc.errno in (errno.ENOSPC,errno.EDQUOT),
                'transient_io':isinstance(exc,OSError) and exc.errno in TRANSIENT_ERRNOS,
                'finished_at':now(),'elapsed_s':round(time.monotonic()-started,3),
                'traceback':traceback.format_exc()[-6000:]}

def worker(root,state,workers=2,interval=30):
    state=Path(state);state.mkdir(parents=True,exist_ok=True)
    lock=(state/'worker.lock').open('w');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    os.nice(10)
    # Bound the entire process tree to two currently allowed CPUs.
    cpus=sorted(os.sched_getaffinity(0))[:workers];os.sched_setaffinity(0,cpus)
    rid=recipe();path=state/'status.json'
    try:previous=read_json(path)
    except (OSError,ValueError):previous={}
    rows=previous.get('items',{}) if previous.get('recipe')==rid else {}
    for row in rows.values():
        if row.get('state')=='running' or row.get('storage_full'):
            row['state']='queued';row.pop('storage_full',None)
    running={};stopping=False;last_scan=0;scan_error=None;paused=None;last_scan_at=None;last_storage_probe=0
    storage_checks={}
    def stop(*_):
        nonlocal stopping
        stopping=True
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        while not stopping or running:
            if (state/'STOP').exists():stopping=True
            if not stopping and time.monotonic()-last_scan>=interval:
                try:
                    current=discover(root)
                    rows={k:({**rows[k],**v} if k in rows and rows[k].get('job_id')==v['job_id'] else
                             {**v,'state':'queued','queued_at':now()}) for k,v in current.items()}
                    scan_error=None
                    last_scan_at=now()
                except Exception as exc:scan_error=f'{type(exc).__name__}: {exc}'[:800]
                last_scan=time.monotonic()
            for future,(key,job) in list(running.items()):
                if not future.done():continue
                try:result=future.result()
                except Exception as exc:result={'state':'failed','error':str(exc)[:800]}
                if key in rows and rows[key]['job_id']==job:retry_transient(rows[key],result,time.time())
                if result.get('storage_full') and key in rows:
                    rows[key].update(state='queued',retry_at=time.time()+60)
                    storage_checks[rows[key].get('storage_root',str(root))]=(time.monotonic(),result.get('error','storage full'))
                print(now(),key,result['state'],result.get('error',''),flush=True)
                del running[future]
            if not stopping and not scan_error:
                busy={k for k,_ in running.values()}
                pending=sorted(((k,v) for k,v in rows.items() if v['state']=='queued' and k not in busy and v.get('retry_at',0)<=time.time()),
                               key=lambda pair:pair[1].get('frame_count',0))
                submitted=0;slots=max(0,workers-len(running))
                for key,item in pending:
                    if submitted>=slots:break
                    destination=item.get('storage_root',str(root))
                    checked,error=storage_checks.get(destination,(0,None))
                    if time.monotonic()-checked>=60:
                        try:
                            probe=Path(destination)
                            if probe.is_relative_to(BASE):
                                probe=WORK
                            output_writable(probe);error=None
                        except OSError as exc:error=str(exc)
                        storage_checks[destination]=(time.monotonic(),error)
                    if error:continue
                    item.pop('storage_full',None)
                    item.update(state='running',started_at=now(),attempts=item.get('attempts',0)+1)
                    running[pool.submit(run_item,dict(item))]=(key,item['job_id']);submitted+=1
            blocked_storage={k:v[1] for k,v in storage_checks.items() if v[1]}
            paused=('部分输出目录暂不可写；对应任务保留，新目录继续处理' if blocked_storage else None)
            counts=Counter(r['state'] for r in rows.values())
            payload={'schema':'qc-pointnav-status/1','recipe':rid,'heartbeat':now(),'pid':os.getpid(),
                     'state':'stopping' if stopping else 'running' if running or not paused else 'paused',
                     'workers':workers,'cpu_affinity':cpus,'gpu':False,'total':len(rows),'counts':dict(counts),
                     'scan_interval_s':interval,'last_scan_at':last_scan_at,
                     'last_completed_at':max((r.get('finished_at','') for r in rows.values() if r['state']=='completed'),default=None),
                     'error':scan_error or paused,'blocked_storage_roots':blocked_storage,'items':rows}
            atomic_json(path,payload)
            if stopping and not running:break
            time.sleep(2)
    payload.update(state='stopped',heartbeat=now());atomic_json(path,payload)

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--root',default=DEFAULT_ROOT);p.add_argument('--state',default=DEFAULT_STATE)
    p.add_argument('--workers',type=int,choices=[1,2],default=2);p.add_argument('--interval',type=int,default=30)
    a=p.parse_args();worker(a.root,a.state,a.workers,a.interval)
