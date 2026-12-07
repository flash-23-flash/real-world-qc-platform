"""Read-only progress for the authorized third transfer and first-source reclaim."""
import json
import os
from pathlib import Path
import subprocess
import paramiko

HERE=Path(__file__).resolve().parent
AUDITS=HERE/'rescue_followup_20260922'
info=json.loads((AUDITS/'third_sender_isolated.started.json').read_text())
code=r'''
import json,os,urllib.request
from pathlib import Path
p=Path(LOG);rows=[]
if p.is_file():
 with p.open('rb') as f:
  f.seek(max(0,p.stat().st_size-20000));lines=f.read().decode(errors='replace').splitlines()
 for line in reversed(lines):
  try:rows.append(json.loads(line))
  except ValueError:pass
  if len(rows)==2:break
root=Path('/home/robot/flash/recordings_auto/ex001_robot7/2026-09-22')
runs=[]
for name in ['realworld_run_20260922_105214_8aa9e716','rec_20260922_110742_1575c94d','rec_20260922_114527_79abaee5']:
 s=root/name;files=[x for x in s.rglob('*') if x.is_file()]
 runs.append({'run_id':name,'file_count':len(files),'bytes':sum(x.stat().st_size for x in files),'local_ready':(s/'LOCAL_READY').is_file()})
with urllib.request.urlopen('http://127.0.0.1:8081/api/status',timeout=5) as r:status=json.load(r)
v=os.statvfs(root)
proc=Path('/proc/PID');process={}
if proc.is_dir():
 fields=(proc/'stat').read_text().split(') ',1)[1].split()
 process={'pid':PID,'state':fields[0],'start_ticks':int(fields[19])}
print(json.dumps({'upload':rows,'sender':process,'sources':runs,'disk_available_bytes':v.f_bavail*v.f_frsize,'recorder':{k:status.get(k) for k in ['phase','session_dir','run_id']}}))
'''.replace('LOG',repr(info['log'])).replace('PID',str(info['pid']))
c=paramiko.SSHClient();c.load_host_keys(str(Path.home()/'.ssh/known_hosts'))
try:
 c.connect('PRIVATE_NETWORK_HOST',username='xr',password=os.environ['VLN_ROBOT_PASSWORD'],look_for_keys=False,allow_agent=False,timeout=8,auth_timeout=8)
 i,o,e=c.exec_command('docker exec -i ex001_turing-localization-1 python3 -',timeout=20)
 i.write(code);i.flush();i.channel.shutdown_write()
 out=o.read().decode();err=e.read().decode()
 if o.channel.recv_exit_status():raise RuntimeError(err)
 print(out)
finally:c.close()
for name in ['third_controller.log','third_controller.stderr.log']:
 p=AUDITS/name
 print(json.dumps({'log':name,'tail':p.read_text(encoding='utf-8').splitlines()[-2:] if p.is_file() else []}))
