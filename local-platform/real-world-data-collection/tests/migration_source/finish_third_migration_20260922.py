"""Wait for third publication, full reread/dry-run/reread/reclaim; no retry loop.

Only publication polling retries. A verification or cleanup failure ends the
controller for manual review. Do not launch another controller for this run.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
AUDITS = HERE/'rescue_followup_20260922'
RUN = 'rec_20260922_114527_79abaee5'
ROOT = '/opt/vln-data/USERS/flash/vln-recordings'
FINAL = ROOT+'/raw/ex001_robot7/2026-09-22/'+RUN
GUARDS = ('verify_and_reclaim_session.py','verify_cpfs_session_copy.py','reclaim_verified_source.py')


def emit(event, **fields):
    print(json.dumps(dict(event=event,epoch=time.time(),run_id=RUN,**fields)),flush=True)


def hashes():
    return {n:hashlib.sha256((HERE/n).read_bytes()).hexdigest() for n in GUARDS}


def publication(log):
    code=f'''
import json
from pathlib import Path
p=Path({log!r});lines=[]
if p.is_file():
 with p.open('rb') as f:
  f.seek(max(0,p.stat().st_size-65536));lines=f.read().decode(errors='replace').splitlines()
value={{}}
for line in reversed(lines):
 try:value=json.loads(line);break
 except ValueError:pass
marker=Path({FINAL!r})/'MIGRATION_VERIFIED.json'
print(json.dumps(dict(marker_exists=marker.is_file(),last=value)))
'''
    p=subprocess.run(['ssh','-T','-o','BatchMode=yes','-o','ConnectTimeout=10',
                      'new-dev-01','python3 -'],input=code,text=True,encoding='utf-8',
                     capture_output=True,timeout=40,check=True)
    return json.loads(p.stdout)


def driver(mode, audit, expected_hashes):
    if hashes()!=expected_hashes:raise RuntimeError('Guard code changed; cleanup halted')
    p=subprocess.run([sys.executable,'-u',str(HERE/'verify_and_reclaim_session.py'),
                      '--run-id',RUN,'--audit',str(audit)]+([mode] if mode else []),timeout=2400)
    if p.returncode:raise RuntimeError('Verification/cleanup stopped; no automatic retry: '+str(audit))
    value=json.loads(audit.read_text(encoding='utf-8'))
    wanted='reclaim_complete' if mode=='--apply' else 'dry_run_complete'
    if (value.get('run_id')!=RUN or value.get('destination')!=FINAL
            or value.get('cpfs_reverified') is not True or value.get('status')!=wanted):
        raise RuntimeError('Audit does not confirm requested step')


def main():
    launch=json.loads((AUDITS/'third_transfer.launch_result.json').read_text(encoding='utf-8'))
    if launch.get('run_id')!=RUN or launch.get('status')!='started_not_yet_verified':
        raise RuntimeError('Expected third-only launch audit is unavailable')
    token=launch['token']
    expected_log='/opt/vln-data/USERS/flash/vln-pipeline/minio_migration_'+token+'.log'
    if not token.isalnum() or launch['receiver']['log']!=expected_log:
        raise RuntimeError('Unexpected receiver identity')
    expected_hashes=hashes()
    with (AUDITS/'third_controller.started.json').open('x',encoding='utf-8') as f:
        json.dump(dict(pid=os.getpid(),epoch=time.time(),run_id=RUN,guard_hashes=expected_hashes),f,indent=2)
    deadline=time.monotonic()+6*3600
    try:
        while True:
            if time.monotonic()>deadline:raise RuntimeError('Publication wait expired; source retained')
            try:value=publication(expected_log)
            except (subprocess.SubprocessError,OSError):
                emit('publication_check_unavailable');time.sleep(30);continue
            last=value['last']
            if last.get('event')=='error':raise RuntimeError('Receiver failed; source retained')
            if (value['marker_exists'] and last.get('status')=='published_verified_raw_copy'
                    and last.get('run_id')==RUN and last.get('destination')==FINAL):break
            emit('waiting_for_verified_publication',receiver=last)
            time.sleep(30)
        emit('third_published_waiting_for_metadata_settle')
        time.sleep(30)
        driver(None,AUDITS/'third_reclaim_dryrun.json',expected_hashes)
        driver('--apply',AUDITS/'third_reclaim.json',expected_hashes)
        emit('third_completed',destination=FINAL,ros_control_commands_issued=False)
        return 0
    except Exception as e:
        emit('manual_review_required',error_type=type(e).__name__,error=str(e),automatic_retry=False)
        return 1


if __name__=='__main__':raise SystemExit(main())
