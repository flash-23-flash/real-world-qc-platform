"""Deploy optional depth previews without changing training-export semantics.

Default: read-only remote preflight. Apply requires both candidate and baseline
digests from the reviewed dry-run. Only five converter sources and the running
QC service's contract/validation modules change. Existing launchers/config/data/ready index
are retained. Busy services are never interrupted; no SIGKILL or DB restoration.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent
FILES = ("mcap_to_internnav.py", "internnav_depth_preview.py", "internnav_validation.py",
         "internnav_contract.py", "internnav_sensor.py")
CODE = "/opt/vln-workspace/vln-fleet-sources/multi_root_deploy.rndf1dfa/deployment_20261014T112302Z-d9c71c13/code"
CONVERTER_CODE = "/opt/vln-workspace/vln-qc-team/repair_stage.6htwbh/deployment_20261013T082510Z-cf724e96/code"
REVISION = "ex001-recorded-odom-rgbd-2-dynamic-tf"

REMOTE = r'''
import ast, base64, contextlib, fcntl, hashlib, importlib, json, os, pathlib
import shutil, signal, sqlite3, subprocess, tempfile, time, uuid, urllib.request
from datetime import datetime, timezone

code = pathlib.Path(CODE)
converter_code = pathlib.Path(CONVERTER_CODE)
workspace = pathlib.Path('/opt/vln-workspace/vln-qc-team')
for directory in (code, converter_code, workspace):
    if directory.resolve(strict=True) != directory:
        raise RuntimeError('Unexpected redirected deployment root: ' + str(directory))
converter = str(converter_code/'mcap_to_internnav.py')
interpreter = '/opt/vln-workspace/vln-qc-team/.venv/bin/python'
source_config = str(code.parent/'recording_sources.json')
db_root = pathlib.Path('/opt/vln-data/SHARE/flash/.qc_runtime')
ready_path = pathlib.Path('/opt/vln-data/SHARE/flash/vln-episodes/ready.json')
expected_names = {'mcap_to_internnav.py', 'internnav_depth_preview.py', 'internnav_validation.py',
                  'internnav_contract.py', 'internnav_sensor.py'}
if set(PAYLOAD) != expected_names or set(HASHES) != expected_names:
    raise RuntimeError('Payload scope is not allowlisted')
sources = {name: base64.b64decode(value) for name,value in PAYLOAD.items()}
for name, source in sources.items():
    if hashlib.sha256(source).hexdigest() != HASHES[name]:
        raise RuntimeError('Payload checksum mismatch: ' + name)
    compile(source, name, 'exec')
targets = {'converter/'+name: converter_code/name for name in expected_names}
targets['service/internnav_contract.py'] = code/'internnav_contract.py'
targets['service/internnav_validation.py'] = code/'internnav_validation.py'
for label, target in targets.items():
    if target.is_symlink() or target.resolve() != target or (target.exists() and not target.is_file()):
        raise RuntimeError('Unexpected deployment target: ' + str(target))
    if not target.exists() and label != 'converter/internnav_depth_preview.py':
        raise RuntimeError('Required current source is missing: ' + str(target))

class Busy(RuntimeError): pass

def digest(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()

def mapping_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()

def constants(source):
    result = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            for name in node.targets:
                if isinstance(name, ast.Name) and name.id in {'EXPORT_SCHEMA', 'EXPORT_CONTRACT_REVISION', 'CONVERSION_FILES'}:
                    result[name.id] = ast.literal_eval(node.value)
    return result

candidate_contract = constants(sources['internnav_contract.py'])
if candidate_contract.get('EXPORT_SCHEMA') != 'internnav-v2.1' or candidate_contract.get('EXPORT_CONTRACT_REVISION') != REVISION:
    raise RuntimeError('Optional preview rollout must preserve the training schema/revision')
if 'internnav_depth_preview.py' not in candidate_contract.get('CONVERSION_FILES', ()):
    raise RuntimeError('Preview helper is not included in dependency hashes')
for directory in (code, converter_code):
    current = constants((directory/'internnav_contract.py').read_bytes())
    if any(current.get(key) != candidate_contract[key] for key in ('EXPORT_SCHEMA', 'EXPORT_CONTRACT_REVISION')):
        raise RuntimeError('Current training schema/revision differs from reviewed baseline')
candidate_dependencies = {}
for name in candidate_contract['CONVERSION_FILES']:
    p = converter_code/name
    if not p.resolve().is_relative_to(converter_code) or p.is_symlink():
        raise RuntimeError('Unsafe conversion dependency: ' + name)
    if name in sources: candidate_dependencies[name] = HASHES[name]
    elif p.is_file(): candidate_dependencies[name] = digest(p)
    else: raise RuntimeError('Missing conversion dependency: ' + name)

def proc(pid):
    p = pathlib.Path('/proc')/str(pid)
    try:
        old = (p/'stat').read_text().rsplit(')',1)[1].split()
        args = [v.decode() for v in (p/'cmdline').read_bytes().split(b'\0') if v]
        new = (p/'stat').read_text().rsplit(')',1)[1].split()
        if old[19] != new[19]: return None
        return {'pid': int(pid), 'starttime': new[19], 'state': new[0], 'ppid': int(new[1]),
                'argv': args, 'cwd': str((p/'cwd').resolve())}
    except (FileNotFoundError, ProcessLookupError, PermissionError): return None

def identity(row):
    return row['pid'],row['starttime'],row['ppid'],row['argv'],row['cwd']

def alive(saved):
    for attempt in range(6):
        row = proc(saved['pid'])
        if not row or row['starttime'] != saved['starttime'] or row['state'] == 'Z': return None
        if row['argv'] == saved['argv']: return row
        if not row['argv'] and attempt < 5: time.sleep(.02); continue
        raise RuntimeError('Process argv changed; refusing operation: ' + str(saved['pid']))

def checked_signal(saved, sig):
    if alive(saved):
        try: os.kill(saved['pid'],sig)
        except ProcessLookupError: pass

def freeze(saved):
    checked_signal(saved,signal.SIGSTOP)
    deadline = time.monotonic()+2
    while time.monotonic()<deadline:
        row=alive(saved)
        if not row or row['state'] in {'T','t'}: return
        time.sleep(.02)
    raise RuntimeError('Process did not pause')

def terminate(saved):
    checked_signal(saved,signal.SIGTERM);checked_signal(saved,signal.SIGCONT)
    deadline=time.monotonic()+TIMEOUT
    while time.monotonic()<deadline:
        if not alive(saved):return
        time.sleep(.1)
    raise RuntimeError('Process did not exit; no SIGKILL escalation')

def arg(args,key): return args[args.index(key)+1] if key in args else None

def discover(role,missing_ok=False):
    script='qc_team_server.py' if role=='server' else 'qc_conversion_worker.py'
    wrapper=code.parent/('start_server.sh' if role=='server' else 'start_worker.sh')
    found=[]
    for item in pathlib.Path('/proc').iterdir():
        if not item.name.isdigit():continue
        row=proc(item.name)
        if not row or row['state']=='Z' or str(code/script) not in row['argv']:continue
        args=row['argv']
        if args[0]!=interpreter or row['cwd']!=str(code) or arg(args,'--converter')!=converter:
            raise RuntimeError('Unexpected interpreter/cwd/converter: '+role)
        expected={'--root':'/opt/vln-data/USERS/flash/vln-recordings',
                  '--cache':'/opt/vln-data/USERS/flash/vln-timeline/cache',
                  '--qc-root':'/opt/vln-data/USERS/flash/vln-timeline/qc',
                  '--output-root':'/opt/vln-data/SHARE/flash/vln-episodes','--export-date':'20261007'}
        if role=='server': expected.update({'--port':'8096',
            '--static':'/opt/vln-data/USERS/flash/vln-qc-team/release_20261009/replay_static',
            '--annotations-root':'/opt/vln-data/USERS/flash/vln-timeline/annotations'})
        else:expected['--poll-seconds']='10'
        if any(arg(args,k)!=v for k,v in expected.items()) or '--shared-output' not in args:
            raise RuntimeError('Unexpected service data arguments: '+role)
        parent=proc(row['ppid'])
        if not parent or parent['argv']!=['bash',str(wrapper)]:
            raise RuntimeError('Unexpected restart supervisor: '+role)
        env=(pathlib.Path('/proc')/str(row['pid'])/'environ').read_bytes().split(b'\0')
        config=[x.split(b'=',1)[1].decode() for x in env if x.startswith(b'VLN_RECORDING_SOURCES_CONFIG=')]
        if config!=[source_config]:raise RuntimeError('Source config changed: '+role)
        found.append({'child':row,'parent':parent})
    if not found and missing_ok:return None
    if len(found)!=1:raise RuntimeError('Expected one '+role+': '+str(len(found)))
    return found[0]

def read_db(name,query):
    with sqlite3.connect((db_root/name).as_uri()+'?mode=ro',uri=True,timeout=2) as con:
        return con.execute(query).fetchall()

def tasks():
    jobs=[dict(zip(('session_id','status'),row)) for row in read_db('workflow.sqlite3',
        "SELECT session_id,status FROM jobs WHERE status IN ('queued','running')")]
    scans=[json.loads(r[0]) for r in read_db('scan_jobs.sqlite3','SELECT body FROM scans')]
    return {'conversions':jobs,'scans':[{'session_id':r['session_id'],'status':r['status']}
            for r in scans if r.get('status') in {'queued','running'}]}

def require_idle():
    active=tasks()
    if any(active.values()):raise Busy('Queued/running conversion or scan; retry later')
    for item in pathlib.Path('/proc').iterdir():
        if not item.name.isdigit():continue
        row=proc(item.name)
        if row and row['state']!='Z' and converter in row['argv'] and row['argv'].index(converter)<4:
            raise Busy('Converter process still executing; retry later')
    return active

def active_requests(server):
    inodes=set()
    for fd in (pathlib.Path('/proc')/str(server['pid'])/'fd').iterdir():
        try:
            value=os.readlink(fd)
            if value.startswith('socket:['):inodes.add(value[8:-1])
        except OSError:pass
    rows=[]
    for table in ('tcp','tcp6'):
        for line in (pathlib.Path('/proc/net')/table).read_text().splitlines()[1:]:
            cols=line.split()
            if int(cols[1].rsplit(':',1)[1],16)==8096 and cols[9] in inodes and cols[3]!='0A':
                rows.append({'state':cols[3],'inode':cols[9]})
    return rows

def ensure_no_requests(server):
    if active_requests(server):raise Busy('An HTTP request is in progress; retry later')

def success_snapshot():
    rows=read_db('workflow.sqlite3',"SELECT * FROM jobs WHERE status='succeeded' ORDER BY id")
    return {'count':len(rows),'sha256':mapping_digest(rows),'ids':[r[0] for r in rows]}

def verify_history(expected):
    current=success_snapshot()
    if current!=expected:raise RuntimeError('Successful job history changed; no automatic DB restoration')
    if digest(ready_path)!=ready_sha:raise RuntimeError('Ready index changed; no automatic DB restoration')

@contextlib.contextmanager
def quiet_db_transactions():
    # Reserve existing DBs without UPDATE/INSERT. A frozen thread holding a
    # transaction causes refusal, so no in-flight write is terminated.
    connections=[]
    try:
        for name in ('qc.sqlite3','workflow.sqlite3','scan_jobs.sqlite3'):
            con=sqlite3.connect((db_root/name).as_uri()+'?mode=rw',uri=True,timeout=.3)
            connections.append(con)
            try:con.execute('BEGIN IMMEDIATE')
            except sqlite3.OperationalError as exc:raise Busy('DB write transaction is in progress: '+name) from exc
        yield
    finally:
        for con in reversed(connections):
            con.rollback();con.close()

def old_approval_compatibility():
    # Import only lightweight definitions; do not instantiate workflow/store or
    # reconcile records. Prove the new byte hashes preserve all old approvals.
    import sys
    sys.path.insert(0,str(code))
    from qc_workflow import _same_approval_across_code_upgrade
    rows=read_db('workflow.sqlite3',"SELECT payload_json FROM jobs WHERE status='succeeded'")
    for row in rows:
        old=json.loads(row[0]);new=dict(old,converter_sha256=HASHES['mcap_to_internnav.py'],
                                      converter_dependencies=candidate_dependencies)
        if not _same_approval_across_code_upgrade(old,new):
            raise RuntimeError('Candidate bytes would invalidate a successful approval')
    return len(rows)

def http(path):
    with urllib.request.urlopen('http://127.0.0.1:8096'+path,timeout=4) as response:return json.load(response)

def server_health(old_pid):
    deadline=time.monotonic()+TIMEOUT;error=None
    while time.monotonic()<deadline:
        try:
            row=discover('server')
            if row['child']['pid']==old_pid:raise RuntimeError('Old server still present')
            if identity(row['parent'])!=identity(before['server']['parent']):raise RuntimeError('Supervisor changed')
            health=http('/api/timeline/health');board=http('/api/qc/workflow')
            if health.get('ok') is not True or 'assignments' not in board:raise RuntimeError('Invalid health response')
            return {'pid':row['child']['pid'],'health':health,'summary':board.get('summary')}
        except Exception as exc:error=str(exc);time.sleep(.2)
    raise RuntimeError('Server health failed: '+str(error))

def import_candidate():
    # -B prevents bytecode writes. No conversion or data validation is invoked.
    probe="import sys,json;sys.path.insert(0,"+repr(str(converter_code))+");import internnav_contract,internnav_depth_preview,internnav_validation,mcap_to_internnav;print(json.dumps(internnav_contract.conversion_dependencies()))"
    result=subprocess.run([interpreter,'-B','-c',probe],cwd=converter_code,check=True,
                          text=True,capture_output=True,timeout=TIMEOUT)
    if json.loads(result.stdout)!=candidate_dependencies:raise RuntimeError('Installed dependency hashes differ')

before={role:discover(role) for role in ('server','worker')}
baseline={name:digest(p) if p.exists() else None for name,p in targets.items()}
baseline_digest=mapping_digest(baseline)
ready_sha=digest(ready_path);successes=success_snapshot()
compatible=old_approval_compatibility()
if successes['count']!=EXPECTED_SUCCEEDED or compatible!=EXPECTED_SUCCEEDED:
    raise RuntimeError('Successful job count changed from reviewed baseline: '+str(successes['count']))
report={'mode':'apply' if APPLY else 'dry-run','bundle_sha256':BUNDLE,'baseline_sha256':baseline_digest,
        'target_hashes':baseline,'candidate_hashes':HASHES,'targets':{k:str(v) for k,v in targets.items()},
        'candidate_dependencies':candidate_dependencies,'contract_revision':REVISION,
        'ready_sha256':ready_sha,'successful_jobs':successes,'compatible_successful_approvals':compatible,
        'services':before,'source_config':source_config,'converter':converter,'tasks':tasks(),
        'active_http_requests':active_requests(before['server']['child'])}
if not APPLY:print(json.dumps(report),flush=True)
else:
    if baseline_digest!=EXPECTED_BASELINE:raise RuntimeError('Remote baseline changed since dry-run')
    lock=(code.parent/'.qc_server_deploy.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    require_idle()
    operation=pathlib.Path(tempfile.mkdtemp(prefix='depth_preview_deploy.',dir=workspace))
    backups=operation/'backups';backups.mkdir()
    saved={}
    for label,target in targets.items():
        entry={'path':str(target),'existed':target.exists(),'sha256':baseline[label]}
        if target.exists():
            dest=backups/label.replace('/','__');shutil.copy2(target,dest)
            entry.update(backup=str(dest),mode=target.stat().st_mode&0o777)
        saved[label]=entry
    journal=operation/'manifest.json';manifest=dict(report,operation=str(operation),files=saved,state='prepared',events=[])
    def log(event,**details):
        manifest['events'].append({'at':datetime.now(timezone.utc).isoformat(),'event':event,**details})
        temp=journal.with_suffix('.tmp');temp.write_text(json.dumps(manifest,indent=2),encoding='utf8');os.replace(temp,journal)
    def replace_bytes(target,source,mode):
        temp=target.with_name(target.name+'.preview-'+uuid.uuid4().hex)
        try:
            with temp.open('xb') as stream:stream.write(source);stream.flush();os.fsync(stream.fileno())
            temp.chmod(mode);os.replace(temp,target)
        finally:
            if temp.exists():temp.unlink()
    parents=[];children=[];changed=[]
    log('prepared')
    try:
        for role in ('server','worker'):
            if identity(discover(role)['child'])!=identity(before[role]['child']):raise RuntimeError('Service changed')
            parents.append(before[role]['parent']);freeze(parents[-1])
        children.append(before['server']['child']);freeze(children[-1]);ensure_no_requests(children[-1])
        children.append(before['worker']['child']);freeze(children[-1]);require_idle()
        with quiet_db_transactions():
            verify_history(successes)
            if any((digest(p) if p.exists() else None)!=baseline[label] for label,p in targets.items()):
                raise RuntimeError('Production source changed since backup')
            terminate(before['server']['child']);terminate(before['worker']['child'])
            for label,target in targets.items():
                name=target.name;replace_bytes(target,sources[name],saved[label].get('mode',0o644));changed.append(label)
            import_candidate();verify_history(successes)
            log('published_and_import_checked')
        checked_signal(before['server']['parent'],signal.SIGCONT)
        health=server_health(before['server']['child']['pid']);verify_history(successes);log('server_healthy',**health)
        worker_started=datetime.now(timezone.utc).isoformat()
        checked_signal(before['worker']['parent'],signal.SIGCONT)
        deadline=time.monotonic()+TIMEOUT
        while True:
            worker=discover('worker',missing_ok=True);verify_history(successes)
            if worker and worker['child']['pid']!=before['worker']['child']['pid']:
                if identity(worker['parent'])!=identity(before['worker']['parent']):raise RuntimeError('Worker supervisor changed')
                # Every former success must retain its exact job ID/status after
                # the restarted worker has reconciled it at least once.
                rows=read_db('workflow.sqlite3',"SELECT job_id,status,updated_at FROM current_jobs WHERE job_id IN (SELECT id FROM jobs WHERE status='succeeded')")
                if len(rows)==EXPECTED_SUCCEEDED and all(jid in successes['ids'] and status=='succeeded' and updated>=worker_started for jid,status,updated in rows):break
            if time.monotonic()>=deadline:raise RuntimeError('Worker did not finish a history-preserving reconciliation')
            time.sleep(.25)
        require_idle();manifest['state']='committed';log('committed',worker_pid=worker['child']['pid'])
    except BaseException as failure:
        manifest['state']='busy' if isinstance(failure,Busy) else 'aborted';log('failure',error=str(failure))
        if changed:
            try:
                for parent in parents:freeze(parent)
                running=[]
                for role in ('server','worker'):
                    row=discover(role,missing_ok=True)
                    if row:
                        children.append(row['child']);freeze(row['child'])
                        if role=='server':ensure_no_requests(row['child'])
                        running.append(row['child'])
                require_idle()
                with quiet_db_transactions():
                    for child in running:terminate(child)
                    for label in reversed(changed):
                        target=targets[label];entry=saved[label]
                        if digest(target)!=HASHES[target.name]:raise RuntimeError('Concurrent source update prevents rollback')
                        if entry['existed']:
                            copy=pathlib.Path(entry['backup'])
                            if digest(copy)!=entry['sha256']:raise RuntimeError('Rollback backup checksum differs')
                            replace_bytes(target,copy.read_bytes(),entry['mode'])
                        else:target.unlink()
                    log('original_sources_restored')
                checked_signal(before['server']['parent'],signal.SIGCONT)
                recovered=server_health(before['server']['child']['pid'])
                manifest['state']='rolled_back';log('rolled_back',**recovered)
            except BaseException as recovery:
                manifest['state']='rollback_deferred_manual_recovery_required';log('rollback_deferred',error=str(recovery))
        if isinstance(failure,Busy) and not changed:raise SystemExit(3)
        raise
    finally:
        errors=[]
        for saved_process in children+parents:
            try:checked_signal(saved_process,signal.SIGCONT)
            except Exception as error:errors.append({'pid':saved_process['pid'],'error':str(error)})
        if errors:manifest['state']='resume_failed_manual_recovery_required'
        log('resume_attempts_complete',errors=errors)
        print(json.dumps({'manifest':str(journal),'state':manifest['state'],'resume_errors':errors}),flush=True)
        if errors:raise RuntimeError('Could not resume all service processes')
'''


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host",default="new-dev-01")
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--expected-bundle-sha256")
    parser.add_argument("--expected-baseline-sha256")
    parser.add_argument("--expected-succeeded",type=int,default=107)
    parser.add_argument("--timeout",type=float,default=60)
    args=parser.parse_args()
    if not 1<=args.timeout<=60:parser.error("timeout must be between 1 and 60 seconds")
    data={name:(ROOT/name).read_bytes() for name in FILES}
    hashes={name:hashlib.sha256(source).hexdigest() for name,source in data.items()}
    bundle=hashlib.sha256(json.dumps(hashes,sort_keys=True).encode()).hexdigest()
    if args.apply and (args.expected_bundle_sha256!=bundle or not args.expected_baseline_sha256):
        parser.error("apply requires matching tested bundle digest and remote baseline digest from dry-run; current bundle="+bundle)
    payload={name:base64.b64encode(source).decode("ascii") for name,source in data.items()}
    values={"CODE":CODE,"CONVERTER_CODE":CONVERTER_CODE,"REVISION":REVISION,"PAYLOAD":payload,"HASHES":hashes,
            "BUNDLE":bundle,"APPLY":args.apply,"TIMEOUT":args.timeout,"EXPECTED_BASELINE":args.expected_baseline_sha256,
            "EXPECTED_SUCCEEDED":args.expected_succeeded}
    bootstrap="".join(key+"="+repr(value)+"\n" for key,value in values.items())
    result=subprocess.run(["ssh","-o","BatchMode=yes","-o","ConnectTimeout=15",args.host,
                           "/opt/vln-workspace/vln-qc-team/.venv/bin/python","-B","-"],
                          input=bootstrap+REMOTE,text=True,encoding="utf8")
    raise SystemExit(result.returncode)


if __name__=="__main__":main()
