from pathlib import Path
import json,sys,subprocess,uuid,shutil
from routes import BASE,WORK,category
from qc_episode_layout import dataset_relative_path
from qc_episode_publication import publication_lock,assert_current
from qc_workflow import atomic_json,now,packed,recording_date_fields
from internnav_contract import common_training_capabilities

from qc_runtime import OSS_PYTHON

def transfer(files):
    subprocess.run([OSS_PYTHON, str(Path(__file__).with_name('upload.py'))],input=json.dumps([(str(a),str(b)) for a,b in files]).encode(),check=True)

def publish(workflow,staging,payload,job_id,owner,robot,exported,source_hashes):
    sid=payload['session_id'];config=payload['config'];date=config['export_date']
    source=workflow.qc.sources.resolve(payload['source']['source_ref'],sid)
    episode=json.loads((source/'episode.json').read_text(encoding='utf-8-sig'))
    capture=config.get('recording_date')
    if not capture:
        day=recording_date_fields({'id':sid,'started_at':episode.get('started_at') or episode.get('start_time')})['recorded_date']
        if not day: raise ValueError('Cannot publish without a source recording date')
        capture=day.replace('-','')
    root=BASE/category(robot,sid,episode,source);attempt=uuid.uuid4().hex
    audit=root/'_internal'/'jobs'/job_id/attempt
    files=[];datasets=[]
    for index,segment in enumerate(exported):
        rel=dataset_relative_path(segment['task_type'],date,robot,sid,index,job_id,recording_date=capture)
        task, day, name = rel.parts
        if day != capture: raise ValueError('Unexpected recording day in Episode layout')
        target=root/task/day[:6]/day/(name+'_'+attempt)
        src=staging/segment['path'];assert src.resolve().parent==staging.resolve() and not src.is_symlink()
        data=dict(segment,path=str(target),batch_date=date,recording_date=capture,robot_id=robot)
        marker=dict(layout=config['export_layout'],batch_date=date,batch_date_is_capture_date=False,recording_date=capture,job_id=job_id,session_id=sid,robot_id=robot,segment_id=segment['segment_id'],segment_index=index,task_type=segment['task_type'],source_ref=payload['source']['source_ref'],qc_document_version=payload['document']['version'],raw_read_only=True,training_capabilities=segment.get('training_capabilities',[]),training_readiness_scope='declared_capabilities_only',export_schema=config['export_schema'],training_ready=segment.get('training_ready') is True)
        atomic_json(src/'qc_export.json',marker)
        for f in src.rglob('*'):
            if f.is_symlink():raise ValueError('Unexpected symlink in converted dataset')
            if f.is_file():files.append((f,target/f.relative_to(src)))
        datasets.append(data)
    assert datasets
    result=dict(path=str(audit),manifest=str(audit/'manifest.json'),publication_id=attempt,export_layout=config['export_layout'],export_date=date,recording_date=capture,segment_count=len(datasets),frame_count=sum(d['frame_count'] for d in datasets),training_ready=all(d.get('training_ready') is True for d in datasets),export_schema=config['export_schema'],training_capabilities=common_training_capabilities(datasets),training_readiness_scope='declared_capabilities_only',segments=datasets,datasets=datasets,storage_backend='oss')
    manifest=dict(result,schema='qc-approved-episodes/3',job_id=job_id,session_id=sid,qc_document_version=payload['document']['version'],source_files=source_hashes,raw_read_only=True,created_at=now())
    atomic_json(staging/'manifest.json',manifest)
    transfer(files+[(f,audit/f.name) for f in staging.iterdir() if f.is_file()])
    atomic_json(staging/'SUCCESS.json',dict(job_id=job_id,completed_at=now()))
    transfer([(staging/'SUCCESS.json',audit/'SUCCESS.json')])
    with publication_lock(workflow) as con:
        assert_current(workflow,con,payload,job_id,owner)
        con.execute("UPDATE jobs SET status='succeeded',output_json=?,error=NULL,owner=NULL,lease_until=NULL,available_at=0,updated_at=? WHERE id=?",(packed(result),now(),job_id))
        con.execute("UPDATE current_jobs SET status='succeeded',reason='',updated_at=? WHERE job_id=?",(now(),job_id))
        workflow._write_ready_index(con)
    return result
