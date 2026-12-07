"""Start only the read-only migration helper, isolated from the recorder worker."""
import argparse
import json
import os
from pathlib import Path
import shlex
import paramiko

RUNS = {"realworld_run_20260922_105214_8aa9e716", "rec_20260922_110742_1575c94d",
        "rec_20260922_114527_79abaee5"}
p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--run-id', required=True, choices=sorted(RUNS))
p.add_argument('--prefix', required=True)
p.add_argument('--token', required=True)
p.add_argument('--python', default='/home/robot/flash/.venv/bin/python',
               choices=('/home/robot/flash/.venv/bin/python',
                        '/home/robot/flash/migration_venv_3eff4a5070/bin/python'),
               help='Existing recording environment or the isolated third-migration runtime')
p.add_argument('--after-log', help='Wait for the second recording uploader to complete; first recording only')
args = p.parse_args()
assert args.token.isalnum()
code = Path(__file__).with_name('minio_robot_send.py').read_text(encoding='utf-8')
if args.after_log:
    assert args.run_id == 'realworld_run_20260922_105214_8aa9e716'
    assert args.after_log == '/dev/shm/flash_migration_864de2b9second.log'
    code = f'''
import json,time
from pathlib import Path
deadline=time.monotonic()+7200
print(json.dumps(dict(event='queued_after_second_upload',epoch=time.time())),flush=True)
while True:
    if time.monotonic()>deadline:raise RuntimeError('Queue timeout; no source changes')
    lines=Path({args.after_log!r}).read_text().splitlines()
    completed=False
    for line in lines:
        try:row=json.loads(line)
        except ValueError:continue
        if row.get('event')=='minio_staging_complete_source_untouched' and row.get('run_id')=='rec_20260922_110742_1575c94d':completed=True
    if completed:break
    if any('Traceback (most recent call last)' in x for x in lines):raise RuntimeError('Previous upload failed; queue stopped without source changes')
    time.sleep(5)
exec(compile({code!r},'minio_robot_send.py','exec'))
'''
log = '/dev/shm/flash_migration_' + args.token + '.log'
cmd = ['/usr/bin/ionice', '-c2', '-n7', '/usr/bin/nice', '-n', '10',
       args.python, '-u', '-c', code,
       '--run-id', args.run_id, '--prefix', args.prefix, '--workers', '2']
remote = f'''
import os,subprocess,json
path={log!r}
with open(path,'xb',buffering=0) as stream:
    os.chmod(path,0o600)
    child=subprocess.Popen({cmd!r},stdin=subprocess.DEVNULL,stdout=stream,stderr=stream,start_new_session=True)
print(json.dumps(dict(pid=child.pid,log=path,run_id={args.run_id!r},prefix={args.prefix!r})))
'''
c = paramiko.SSHClient()
c.load_host_keys(str(Path.home()/'.ssh/known_hosts'))
c.connect('PRIVATE_NETWORK_HOST',username='xr',password=os.environ['VLN_ROBOT_PASSWORD'],
          look_for_keys=False,allow_agent=False,timeout=8,auth_timeout=8)
try:
    i,o,e=c.exec_command('docker exec -i ex001_turing-localization-1 python3 -')
    i.write(remote);i.flush();i.channel.shutdown_write()
    out=o.read().decode();err=e.read().decode();rc=o.channel.recv_exit_status()
    if rc:raise RuntimeError(err)
    print(out,flush=True)
finally:
    c.close()
