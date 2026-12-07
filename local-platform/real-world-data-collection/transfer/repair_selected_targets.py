#!/usr/bin/env python3
"""Scoped recovery for explicitly approved failed conversion jobs.

This is intentionally not the normal worker: it holds the worker lock, swaps
in one already-reviewed converter, and claims only the listed failed jobs by
CAS.  It never changes annotations or source recordings.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time

OP = Path('/opt/vln-workspace/vln-qc-team/repair_stage.6htwbh/deployment_20261013T082510Z-cf724e96')
CODE = OP / 'code'
NEXT = CODE / 'mcap_to_internnav.py.next-20261013'
LIVE = CODE / 'mcap_to_internnav.py'
QC = Path('/opt/vln-data/USERS/flash/vln-timeline/qc')
RAW = Path('/opt/vln-data/USERS/flash/vln-recordings')
CACHE = Path('/opt/vln-data/USERS/flash/vln-timeline/cache')
OUTPUT = Path('/opt/vln-data/SHARE/flash/vln-episodes')
TARGETS = {
    '381quanwujianlaji_20261007_045634_da01277e':
        ('76f834e8dfc38d9ef9df9b93ebdf7e0cdac313d6f507273ac1c2cb86edf3ca14', 3),
    'rec_20260924_151957_6944e678':
        ('44e5d6188d76519780d9c071528c2304140fdcf42eac97ec34d0adc0d09e376d', 5),
    '9F-026_20261005_152115_1ad2b818':
        ('577dbd3aeabf5cc32c1b08a5121de204b556815dbf741a8bb4c1d58a3a56b826', 2),
}


def now():
    return datetime.now(timezone.utc).isoformat()


def exact_claim(workflow, sid, job_id, owner, version):
    with closing(workflow._connect()) as con, con:
        con.execute('BEGIN IMMEDIATE')
        row = con.execute(
            "SELECT j.* FROM jobs j JOIN current_jobs c ON c.job_id=j.id "
            "WHERE c.session_id=? AND j.id=? AND c.status='queued' AND j.status='queued'",
            (sid, job_id)).fetchone()
        if not row or row['attempts'] >= 3 or row['available_at'] > time.time():
            raise RuntimeError('target queued state changed before claim: ' + sid)
        payload = json.loads(row['payload_json'])
        if payload['document']['version'] != version:
            raise RuntimeError('human annotation changed before claim: ' + sid)
        stamp = time.time()
        changed = con.execute(
            "UPDATE jobs SET status='running',attempts=attempts+1,owner=?,lease_until=?,updated_at=? "
            "WHERE id=? AND status='queued' AND attempts=?",
            (owner, stamp + 900, now(), job_id, row['attempts']))
        if changed.rowcount != 1:
            raise RuntimeError('target claim CAS failed: ' + sid)
        con.execute("UPDATE current_jobs SET status='running',updated_at=? WHERE session_id=? AND job_id=?",
                    (now(), sid, job_id))
        result = dict(row)
        result.pop('payload_json')
        result.update(status='running', owner=owner, attempts=row['attempts'] + 1, payload=payload)
        return result


def main():
    sys.path.insert(0, str(CODE))
    from qc_store import QCStore
    from qc_workflow import QCWorkflow
    from qc_conversion_worker import run_job, worker_lock

    expected_hash = hashlib.sha256(NEXT.read_bytes()).hexdigest()
    compile(NEXT.read_bytes(), str(NEXT), 'exec')
    owner = 'selected-repair-' + str(os.getpid())
    with worker_lock(QC):
        os.replace(NEXT, LIVE)
        actual_hash = hashlib.sha256(LIVE.read_bytes()).hexdigest()
        if actual_hash != expected_hash:
            raise RuntimeError('converter hash changed during atomic replacement')
        qc = QCStore(QC, RAW, CACHE)
        workflow = QCWorkflow(qc, OUTPUT, LIVE, shared_output=True, export_date='20261007')
        for sid, (old_job, version) in TARGETS.items():
            item = {'session_id': sid, 'old_job': old_job, 'started_at': now()}
            try:
                document = qc.document(sid, {})['document']
                if document['version'] != version:
                    raise RuntimeError('human annotation version changed')
                reference = workflow._reference(sid, document.get('source_ref'))
                queued = workflow.reconcile(sid, reference, retry_failed_job_id=old_job)
                if queued['status'] != 'queued':
                    raise RuntimeError('retry did not become queued')
                job = exact_claim(workflow, sid, queued['job_id'], owner, version)
                item['job_id'] = queued['job_id']
                item['published'] = bool(run_job(workflow, job))
                with closing(workflow._connect()) as con:
                    row = con.execute(
                        'SELECT c.status,c.reason,j.output_json FROM current_jobs c JOIN jobs j ON j.id=c.job_id '
                        'WHERE c.session_id=?', (sid,)).fetchone()
                item.update(status=row['status'], reason=row['reason'],
                            output=json.loads(row['output_json']) if row['output_json'] else None)
            except Exception as exc:
                item.update(status='error', error=f'{type(exc).__name__}: {exc}')
            item['completed_at'] = now()
            print(json.dumps(item, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    while True:
        try:
            main()
            break
        except BlockingIOError:
            # The normal worker may be converting another queued record;
            # wait for its same lock rather than interrupting it.
            time.sleep(5)
