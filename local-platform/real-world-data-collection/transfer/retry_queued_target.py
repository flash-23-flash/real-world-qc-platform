#!/usr/bin/env python3
"""Retry one current queued target after a converter dependency update."""
from contextlib import closing
from datetime import datetime, timezone
import json, os, sys, time
from pathlib import Path

OP=Path('/opt/vln-workspace/vln-qc-team/repair_stage.6htwbh/deployment_20261013T082510Z-cf724e96')
CODE=OP/'code'; QC=Path('/opt/vln-data/USERS/flash/vln-timeline/qc')
RAW=Path('/opt/vln-data/USERS/flash/vln-recordings'); CACHE=Path('/opt/vln-data/USERS/flash/vln-timeline/cache')
OUTPUT=Path('/opt/vln-data/SHARE/flash/vln-episodes')
SID='rec_20260924_151957_6944e678'; EXPECTED_QUEUED='0bead889392931c842ea06afb264f2993685054423ba77f1fcc2aae4a478017e'; VERSION=5

def now(): return datetime.now(timezone.utc).isoformat()
def claim(wf,sid,jid,owner):
 with closing(wf._connect()) as con,con:
  con.execute('BEGIN IMMEDIATE'); row=con.execute("SELECT j.* FROM jobs j JOIN current_jobs c ON c.job_id=j.id WHERE c.session_id=? AND j.id=? AND c.status='queued' AND j.status='queued'",(sid,jid)).fetchone()
  if not row or row['attempts']>=3: raise RuntimeError('queued CAS state changed')
  payload=json.loads(row['payload_json']);
  if payload['document']['version']!=VERSION: raise RuntimeError('annotation version changed')
  stamp=time.time(); changed=con.execute("UPDATE jobs SET status='running',attempts=attempts+1,owner=?,lease_until=?,updated_at=? WHERE id=? AND status='queued' AND attempts=?",(owner,stamp+900,now(),jid,row['attempts']))
  if changed.rowcount!=1: raise RuntimeError('claim CAS failed')
  con.execute("UPDATE current_jobs SET status='running',updated_at=? WHERE session_id=? AND job_id=?",(now(),sid,jid)); v=dict(row);v.pop('payload_json');v.update(status='running',owner=owner,attempts=row['attempts']+1,payload=payload);return v

def main():
 sys.path.insert(0,str(CODE)); from qc_store import QCStore; from qc_workflow import QCWorkflow; from qc_conversion_worker import run_job,worker_lock
 with worker_lock(QC):
  qc=QCStore(QC,RAW,CACHE); wf=QCWorkflow(qc,OUTPUT,CODE/'mcap_to_internnav.py',shared_output=True,export_date='20261007'); doc=qc.document(SID,{})['document']
  if doc['version']!=VERSION: raise RuntimeError('annotation changed')
  ref=wf._reference(SID,doc.get('source_ref')); current=wf.reconcile(SID,ref)
  if current['job_id']==EXPECTED_QUEUED: raise RuntimeError('dependency update did not create a new job')
  job=claim(wf,SID,current['job_id'],'queued-repair-'+str(os.getpid())); ok=run_job(wf,job); print(json.dumps({'sid':SID,'job_id':job['id'],'published':bool(ok),'finished':now()}))
if __name__=='__main__':
 while True:
  try: main();break
  except BlockingIOError: time.sleep(5)
