"""Read-only status for the two dedicated migration jobs, not playback readiness."""
import json
import os
from pathlib import Path
import subprocess
import paramiko

robot_code = '''
import json,os,urllib.request
from pathlib import Path
rows={}
for which in ('second','first'):
    p=Path('/dev/shm/flash_migration_864de2b9'+which+'.log')
    for line in reversed(p.read_text().splitlines()):
        try:rows[which]=json.loads(line);break
        except ValueError:continue
with urllib.request.urlopen('http://127.0.0.1:8081/api/status',timeout=5) as r:s=json.load(r)
v=os.statvfs('/home/robot/flash/recordings_auto')
print(json.dumps(dict(upload=rows,recorder=dict(phase=s.get('phase'),session_dir=s.get('session_dir')),
                     disk=dict(available_bytes=v.f_bavail*v.f_frsize,free_with_reserved_bytes=v.f_bfree*v.f_frsize))))
'''
dev_code = '''
import json
from pathlib import Path
root=Path('/opt/vln-data/USERS/flash')
rows={}
for which,run in (('second','rec_20260922_110742_1575c94d'),('first','realworld_run_20260922_105214_8aa9e716')):
    p=root/'vln-pipeline'/('minio_migration_864de2b9'+which+'.log')
    lines=p.read_text().splitlines()
    value=json.loads(lines[-1]) if lines else {}
    marker=root/'vln-recordings/raw/ex001_robot7/2026-09-22'/run/'MIGRATION_VERIFIED.json'
    value['published_marker_exists']=marker.is_file()
    rows[which]=value
print(json.dumps(rows))
'''
c=paramiko.SSHClient()
c.load_host_keys(str(Path.home()/'.ssh/known_hosts'))
c.connect('PRIVATE_NETWORK_HOST',username='xr',password=os.environ['VLN_ROBOT_PASSWORD'],
          look_for_keys=False,allow_agent=False,timeout=8,auth_timeout=8)
try:
    i,o,e=c.exec_command('docker exec -i ex001_turing-localization-1 python3 -')
    i.write(robot_code);i.flush();i.channel.shutdown_write()
    result=json.loads(o.read())
    if o.channel.recv_exit_status():raise RuntimeError(e.read().decode())
finally:
    c.close()
p=subprocess.run(['ssh','-T','-o','BatchMode=yes','-o','ConnectTimeout=10','new-dev-01','python3 -'],
                 input=dev_code,text=True,capture_output=True,check=True)
result['cpfs']=json.loads(p.stdout)
print(json.dumps(result,indent=2))
