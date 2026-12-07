"""Start the authorized third upload and receiver; never remove source files.

An exclusive audit lock prevents repeated launch. The receiver and robot sender
both keep source checksums, bounded chunks, no-overwrite publication and logs.
Robot password only comes from VLN_ROBOT_PASSWORD; MinIO credentials stay remote.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

HERE = Path(__file__).resolve().parent
AUDITS = HERE/'rescue_followup_20260922'
RUN = 'rec_20260922_114527_79abaee5'
CPFS_ROOT = '/opt/vln-data/USERS/flash/vln-recordings'
PIPELINE = '/opt/vln-data/USERS/flash/vln-pipeline'


def main():
    AUDITS.mkdir(exist_ok=True)
    token=uuid.uuid4().hex[:10]+'third'
    prefix='vln-recordings/migration-rescue/20260922_'+token+'/'+RUN
    info={'started_epoch':time.time(),'run_id':RUN,'prefix':prefix,'token':token,
          'source_deleted':False,'receiver':None,'sender':None}
    path=AUDITS/'third_transfer.started.json'
    with path.open('x',encoding='utf-8') as f:json.dump(info,f,indent=2)
    receiver=(HERE/'minio_cpfs_receive.py').read_text(encoding='utf-8')
    compile(receiver,'minio_cpfs_receive.py','exec')
    log=PIPELINE+'/minio_migration_'+token+'.log'
    args=[PIPELINE+'/.venv/bin/python','-u','-c',receiver,'--prefix',prefix,
          '--run-id',RUN,'--cpfs-root',CPFS_ROOT,'--download-workers','2',
          '--poll','2','--max-wait-seconds','21600']
    remote=f'''
import json,os,subprocess
from pathlib import Path
root=Path({CPFS_ROOT!r})
final=root/'raw/ex001_robot7/2026-09-22'/{RUN!r}
if final.exists() or final.is_symlink():raise RuntimeError('Final destination already exists; no overwrite')
with open({log!r},'xb',buffering=0) as stream:
 os.chmod({log!r},0o600)
 child=subprocess.Popen({args!r},stdin=subprocess.DEVNULL,stdout=stream,stderr=stream,start_new_session=True)
print(json.dumps(dict(pid=child.pid,log={log!r},run_id={RUN!r},prefix={prefix!r})))
'''
    try:
        r=subprocess.run(['ssh','-T','-o','BatchMode=yes','-o','ConnectTimeout=10',
                          'new-dev-01','python3 -'],input=remote,text=True,encoding='utf-8',
                         capture_output=True,timeout=45,check=True)
        info['receiver']=json.loads(r.stdout)
        print(json.dumps({'event':'receiver_started',**info['receiver']}),flush=True)
        r=subprocess.run([sys.executable,str(HERE/'start_robot_minio_rescue.py'),
                          '--run-id',RUN,'--prefix',prefix,'--token',token],
                         text=True,encoding='utf-8',capture_output=True,timeout=45,check=True)
        info['sender']=json.loads(r.stdout)
        info['status']='started_not_yet_verified'
        print(json.dumps({'event':'sender_started',**info['sender']}),flush=True)
    except Exception as e:
        info['status']='startup_needs_review'
        info['error_type']=type(e).__name__
        raise
    finally:
        # Write a separate immutable result, never recreate the exclusive lock.
        with (AUDITS/'third_transfer.launch_result.json').open('x',encoding='utf-8') as f:
            json.dump(info,f,indent=2);f.flush();os.fsync(f.fileno())


if __name__=='__main__':main()
