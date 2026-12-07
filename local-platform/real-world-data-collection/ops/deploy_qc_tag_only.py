"""Deploy required-tag QC changes to the existing shared service.

Dry-run performs read-only remote preflight. Apply requires the tested bundle
digest printed by dry-run. Only qc_store/workflow and three QC assets change;
the existing launchers, source configuration, converter and databases remain.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent
FILES = ("qc_store.py", "qc_workflow.py", "replay_static/qc_workbench.js",
         "replay_static/qc_workbench.css", "replay_static/qc_platform.js")
CODE = "/opt/vln-workspace/vln-fleet-sources/multi_root_deploy.rndf1dfa/deployment_20261014T112302Z-d9c71c13/code"
STATIC = "/opt/vln-data/USERS/flash/vln-qc-team/release_20261009/replay_static"


REMOTE = r'''
import base64, fcntl, hashlib, json, os, pathlib, shutil, signal, sqlite3
import tempfile, time, urllib.request, uuid
from datetime import datetime, timezone

code = pathlib.Path(CODE).resolve(strict=True)
workspace = pathlib.Path('/opt/vln-workspace/vln-qc-team').resolve(strict=True)
static_link = pathlib.Path(STATIC)
static = static_link.resolve(strict=True)
converter = '/opt/vln-workspace/vln-qc-team/repair_stage.6htwbh/deployment_20261013T082510Z-cf724e96/code/mcap_to_internnav.py'
interpreter = '/opt/vln-workspace/vln-qc-team/.venv/bin/python'
source_config = str(code.parent / 'recording_sources.json')
db_root = pathlib.Path('/opt/vln-data/SHARE/flash/.qc_runtime')
expected_names = {'qc_store.py', 'qc_workflow.py', 'replay_static/qc_workbench.js',
                  'replay_static/qc_workbench.css', 'replay_static/qc_platform.js'}
if set(PAYLOAD) != expected_names:
    raise RuntimeError('Unexpected payload scope')
if not static_link.is_symlink() or not static.is_relative_to(workspace):
    raise RuntimeError('Unexpected shared static symlink')
sources = {name: base64.b64decode(value) for name, value in PAYLOAD.items()}
for name, source in sources.items():
    if hashlib.sha256(source).hexdigest() != HASHES[name]:
        raise RuntimeError('Payload checksum mismatch: ' + name)
    if name.endswith('.py'):
        compile(source, str(code / name), 'exec')
targets = {name: ((static / pathlib.Path(name).name) if name.startswith('replay_static/') else code / name)
           for name in sources}
for name, target in targets.items():
    if target.is_symlink() or target.resolve(strict=True) != target or not target.is_file():
        raise RuntimeError('Unexpected redirected deployment target: ' + str(target))

class Busy(RuntimeError):
    pass

def digest(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()

def proc(pid):
    p = pathlib.Path('/proc') / str(pid)
    try:
        s = (p/'stat').read_text().rsplit(')', 1)[1].split()
        args = [x.decode() for x in (p/'cmdline').read_bytes().split(b'\0') if x]
        s2 = (p/'stat').read_text().rsplit(')', 1)[1].split()
        if s[19] != s2[19]: return None
        return {'pid': int(pid), 'starttime': s2[19], 'state': s2[0],
                'ppid': int(s2[1]), 'argv': args, 'cwd': str((p/'cwd').resolve())}
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None

def alive(saved):
    for attempt in range(6):
        current = proc(saved['pid'])
        if not current or current['starttime'] != saved['starttime'] or current['state'] == 'Z':
            return None
        if current['argv'] == saved['argv']: return current
        if not current['argv'] and attempt < 5:
            time.sleep(.02)
            continue
        raise RuntimeError('Process command changed; refusing signal: ' + str(saved['pid']))

def checked_signal(saved, sig):
    if alive(saved):
        try: os.kill(saved['pid'], sig)
        except ProcessLookupError: pass

def freeze(saved):
    checked_signal(saved, signal.SIGSTOP)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        row = alive(saved)
        if not row or row['state'] in {'T', 't'}: return
        time.sleep(.02)
    raise RuntimeError('Process did not pause')

def terminate(saved):
    checked_signal(saved, signal.SIGTERM)
    checked_signal(saved, signal.SIGCONT)
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        if not alive(saved): return
        time.sleep(.1)
    raise RuntimeError('Process did not exit; no SIGKILL escalation')

def arg(args, key):
    return args[args.index(key)+1] if key in args else None

def discover(role, missing_ok=False):
    script = 'qc_team_server.py' if role == 'server' else 'qc_conversion_worker.py'
    launcher = code.parent / ('start_server.sh' if role == 'server' else 'start_worker.sh')
    found = []
    for item in pathlib.Path('/proc').iterdir():
        if not item.name.isdigit(): continue
        row = proc(item.name)
        if not row or row['state'] == 'Z' or str(code/script) not in row['argv']: continue
        args = row['argv']
        if args[0] != interpreter or row['cwd'] != str(code) or arg(args, '--converter') != converter:
            raise RuntimeError('Unexpected service interpreter/cwd/converter: ' + role)
        expected = {'--root': '/opt/vln-data/USERS/flash/vln-recordings',
                    '--cache': '/opt/vln-data/USERS/flash/vln-timeline/cache',
                    '--qc-root': '/opt/vln-data/USERS/flash/vln-timeline/qc',
                    '--output-root': '/opt/vln-data/SHARE/flash/vln-episodes',
                    '--export-date': '20261007'}
        if role == 'server': expected.update({'--port': '8096', '--static': STATIC,
            '--annotations-root': '/opt/vln-data/USERS/flash/vln-timeline/annotations'})
        else: expected['--poll-seconds'] = '10'
        if any(arg(args, key) != val for key, val in expected.items()) or '--shared-output' not in args:
            raise RuntimeError('Unexpected service data parameters: ' + role)
        parent = proc(row['ppid'])
        if not parent or parent['argv'] != ['bash', str(launcher)]:
            raise RuntimeError('Unexpected service supervisor: ' + role)
        env = (pathlib.Path('/proc')/str(row['pid'])/'environ').read_bytes().split(b'\0')
        config = [part.split(b'=', 1)[1].decode() for part in env if part.startswith(b'VLN_RECORDING_SOURCES_CONFIG=')]
        if config != [source_config]: raise RuntimeError('Unexpected source configuration: ' + role)
        found.append({'child': row, 'parent': parent})
    if not found and missing_ok: return None
    if len(found) != 1: raise RuntimeError('Expected exactly one ' + role + ': ' + str(len(found)))
    return found[0]

def tasks():
    with sqlite3.connect('file:' + str(db_root/'workflow.sqlite3') + '?mode=ro', uri=True, timeout=3) as con:
        jobs = [dict(zip(('session_id', 'status'), row)) for row in con.execute(
            "SELECT session_id,status FROM jobs WHERE status IN ('running','queued')")]
    with sqlite3.connect('file:' + str(db_root/'scan_jobs.sqlite3') + '?mode=ro', uri=True, timeout=3) as con:
        scans = [json.loads(row[0]) for row in con.execute('SELECT body FROM scans')]
    return {'conversions': jobs, 'scans': [{'session_id': r['session_id'], 'status': r['status']}
            for r in scans if r.get('status') in {'running', 'queued'}]}

def require_idle():
    try:
        rows = tasks()
    except sqlite3.OperationalError as exc:
        # A paused idle loop may still own a short SQLite transaction. Resume
        # both services and retry later, never replace code under that lock.
        if 'locked' in str(exc).lower():
            raise Busy('QC database transaction is active; resume and retry') from exc
        raise
    if any(row['status'] == 'running' for group in rows.values() for row in group):
        raise Busy('Conversion or scan is running; retry later')
    # A job may have just finished its status update but still own a converter.
    for item in pathlib.Path('/proc').iterdir():
        if not item.name.isdigit(): continue
        row = proc(item.name)
        # Server/worker argv also contain the converter as a --converter
        # option. Only an interpreter actually executing it is a converter.
        if row and row['state'] != 'Z' and converter in row['argv'] and row['argv'].index(converter) < 4:
            raise Busy('Converter process is still present; retry later')
    return rows

def identity(row):
    return (row['pid'], row['starttime'], row['ppid'], row['argv'], row['cwd'])

def active_requests(server):
    """Accepted sockets remain open throughout an HTTP handler's DB writes."""
    inodes = set()
    for fd in (pathlib.Path('/proc')/str(server['pid'])/'fd').iterdir():
        try:
            value = os.readlink(fd)
            if value.startswith('socket:['): inodes.add(value[8:-1])
        except (FileNotFoundError, OSError): pass
    rows = []
    for table in ('tcp', 'tcp6'):
        for line in (pathlib.Path('/proc/net')/table).read_text().splitlines()[1:]:
            cols = line.split()
            if int(cols[1].rsplit(':',1)[1],16) == 8096 and cols[9] in inodes and cols[3] != '0A':
                rows.append({'state': cols[3], 'inode': cols[9]})
    return rows

def ensure_no_requests(server):
    rows = active_requests(server)
    if rows: raise Busy('QC HTTP requests are in progress; retry after they finish: ' + json.dumps(rows))

def http(path):
    with urllib.request.urlopen('http://127.0.0.1:8096' + path, timeout=4) as response:
        return response.read()

def health(expected, old_pid):
    deadline = time.monotonic() + TIMEOUT
    failure = None
    while time.monotonic() < deadline:
        try:
            current = discover('server')
            if current['child']['pid'] == old_pid: raise RuntimeError('Old server still present')
            if current['parent'] != before['server']['parent']:
                # Parent state changes while supervising; compare identity only.
                p = current['parent']; saved = before['server']['parent']
                if (p['pid'],p['starttime'],p['argv']) != (saved['pid'],saved['starttime'],saved['argv']):
                    raise RuntimeError('Server supervisor identity changed')
            timeline = json.loads(http('/api/timeline/health'))
            board = json.loads(http('/api/qc/workflow'))
            if 'assignments' not in board or 'summary' not in board: raise RuntimeError('Invalid workflow')
            if expected.get('qc_store.py') == HASHES['qc_store.py']:
                schema = json.loads(http('/api/timeline/qc/profile'))['profile']['annotation_tag_schema']
                fields = {field['key']: field for field in schema['fields']}
                if schema['version'] != 1 or len(fields) != 13:
                    raise RuntimeError('Required annotation schema was not loaded')
                if [item['value'] for item in fields['scene_type']['options']] != ['xuehua_7f', 'xuehua_9f', 'home']:
                    raise RuntimeError('Scene choices were not loaded')
                if [item['value'] for item in fields['robot_type']['options']] != ['EX001', 'EX002']:
                    raise RuntimeError('Robot choices were not loaded')
            for name, sha in expected.items():
                if name.startswith('replay_static/') and hashlib.sha256(http('/'+pathlib.Path(name).name)).hexdigest() != sha:
                    raise RuntimeError('HTTP asset checksum mismatch: ' + name)
            return {'pid': current['child']['pid'], 'health': timeline, 'workflow_summary': board['summary']}
        except Exception as exc:
            failure = str(exc); time.sleep(.2)
    raise RuntimeError('Server health failed: ' + str(failure))

before = {role: discover(role) for role in ('server', 'worker')}
baseline = {name: digest(target) for name, target in targets.items()}
preflight = {'mode': 'apply' if APPLY else 'dry-run', 'bundle_sha256': BUNDLE,
             'code': str(code), 'static_link': STATIC, 'static_resolved': str(static),
             'source_config': source_config, 'converter': converter, 'services': before,
             'tasks': tasks(), 'active_http_requests': active_requests(before['server']['child']),
             'baseline_sha256': baseline, 'candidate_sha256': HASHES}
if not APPLY:
    print(json.dumps(preflight, ensure_ascii=False), flush=True)
else:
    # Share the lock used by the existing automatic-scan deployment script.
    lock = (code.parent/'.qc_server_deploy.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    require_idle()
    operation = pathlib.Path(tempfile.mkdtemp(prefix='tag_only_deploy.', dir=workspace))
    backup = operation/'backups'; backup.mkdir()
    replacement_static = operation/'replay_static'
    shutil.copytree(static, replacement_static, symlinks=False)
    for name, target in targets.items():
        shutil.copy2(target, backup/pathlib.Path(name).name)
        if name.startswith('replay_static/'):
            dest = replacement_static/pathlib.Path(name).name
            dest.write_bytes(sources[name])
    static_old_link = os.readlink(static_link)
    manifest_path = operation/'manifest.json'
    manifest = dict(preflight, operation=str(operation), state='prepared', events=[],
                    static_previous_link=static_old_link, replacement_static=str(replacement_static),
                    backup_directory=str(backup))
    def log(event, **details):
        manifest['events'].append({'at': datetime.now(timezone.utc).isoformat(), 'event': event, **details})
        tmp = manifest_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, manifest_path)
    def replace_bytes(target, source):
        temp = target.with_name(target.name+'.tag-only-'+uuid.uuid4().hex)
        temp.write_bytes(source); temp.chmod(target.stat().st_mode & 0o777)
        try: os.replace(temp, target)
        finally:
            if temp.exists(): temp.unlink()
    def link_static(destination):
        temp = static_link.with_name(static_link.name+'.tag-only-'+uuid.uuid4().hex)
        temp.symlink_to(destination, target_is_directory=True)
        try: os.replace(temp, static_link)
        finally:
            if temp.is_symlink(): temp.unlink()
    parents, children, changed = [], [], []
    switched_static = False
    log('prepared')
    try:
        for role in ('server', 'worker'):
            if identity(discover(role)['child']) != identity(before[role]['child']):
                raise RuntimeError('Service changed during preflight: ' + role)
            parents.append(before[role]['parent']); freeze(parents[-1])
        children.append(before['server']['child']); freeze(children[-1])
        # A paused server with accepted HTTP sockets may be in a save/submit
        # handler. Resume and retry instead of interrupting that request.
        ensure_no_requests(before['server']['child'])
        children.append(before['worker']['child']); freeze(children[-1])
        require_idle()
        if any(digest(target) != baseline[name] for name,target in targets.items()):
            raise RuntimeError('Concurrent code/static update detected')
        if os.readlink(static_link) != static_old_link:
            raise RuntimeError('Concurrent static link update detected')
        log('idle_and_no_http_requests')
        terminate(before['server']['child']); terminate(before['worker']['child'])
        for name in ('qc_store.py', 'qc_workflow.py'):
            replace_bytes(targets[name], sources[name]); changed.append(name)
        # All three assets become visible together through one symlink swap.
        link_static(replacement_static); switched_static = True
        log('published')
        checked_signal(before['server']['parent'], signal.SIGCONT)
        result = health(HASHES, before['server']['child']['pid'])
        log('server_healthy', **result)
        checked_signal(before['worker']['parent'], signal.SIGCONT)
        deadline = time.monotonic()+TIMEOUT
        while True:
            worker = discover('worker', missing_ok=True)
            if worker and worker['child']['pid'] != before['worker']['child']['pid']:
                if worker['parent']['pid'] != before['worker']['parent']['pid'] or worker['parent']['starttime'] != before['worker']['parent']['starttime']:
                    raise RuntimeError('Worker supervisor changed')
                break
            if time.monotonic() >= deadline: raise RuntimeError('Worker did not restart')
            time.sleep(.2)
        manifest['state'] = 'committed'
        log('committed', worker_pid=worker['child']['pid'])
    except BaseException as failure:
        manifest['state'] = 'busy' if isinstance(failure, Busy) else 'aborted'
        log('failure', error=str(failure))
        if changed or switched_static:
            try:
                for parent in parents: freeze(parent)
                running = []
                for role in ('server', 'worker'):
                    row = discover(role, missing_ok=True)
                    if row:
                        children.append(row['child']); freeze(row['child'])
                        if role == 'server': ensure_no_requests(row['child'])
                        running.append(row['child'])
                require_idle()
                for child in running: terminate(child)
                for name in reversed(changed):
                    if digest(targets[name]) != HASHES[name]:
                        raise RuntimeError('Concurrent backend update prevents rollback: ' + name)
                    replace_bytes(targets[name], (backup/pathlib.Path(name).name).read_bytes())
                if switched_static:
                    if static_link.resolve(strict=True) != replacement_static:
                        raise RuntimeError('Concurrent static update prevents rollback')
                    link_static(static_old_link)
                checked_signal(before['server']['parent'], signal.SIGCONT)
                recovered = health(baseline, before['server']['child']['pid'])
                manifest['state'] = 'rolled_back'
                log('rolled_back', **recovered)
            except BaseException as recovery:
                manifest['state'] = 'rollback_deferred_manual_recovery_required'
                log('rollback_deferred', error=str(recovery))
        if isinstance(failure, Busy) and not (changed or switched_static):
            raise SystemExit(3)
        raise
    finally:
        errors = []
        for saved in children+parents:
            try: checked_signal(saved, signal.SIGCONT)
            except Exception as error: errors.append({'pid': saved['pid'], 'error': str(error)})
        if errors:
            manifest['state'] = 'resume_failed_manual_recovery_required'
        log('resume_attempts_complete', errors=errors)
        print(json.dumps({'manifest': str(manifest_path), 'state': manifest['state'],
                          'bundle_sha256': BUNDLE, 'resume_errors': errors}, ensure_ascii=False), flush=True)
        if errors: raise RuntimeError('Could not resume all deployment processes')
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="new-dev-01")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-bundle-sha256")
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args()
    if not 1 <= args.timeout <= 60:
        parser.error("timeout must be between 1 and 60 seconds")
    data = {name: (ROOT / name).read_bytes() for name in FILES}
    hashes = {name: hashlib.sha256(source).hexdigest() for name, source in data.items()}
    bundle = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    if args.apply and args.expected_bundle_sha256 != bundle:
        parser.error("apply requires the tested bundle digest from dry-run: " + bundle)
    payload = {name: base64.b64encode(source).decode("ascii") for name, source in data.items()}
    bootstrap = ("CODE=" + repr(CODE) + "\nSTATIC=" + repr(STATIC) + "\nPAYLOAD=" + repr(payload)
                 + "\nHASHES=" + repr(hashes) + "\nBUNDLE=" + repr(bundle) + "\nAPPLY=" + repr(args.apply)
                 + "\nTIMEOUT=" + repr(args.timeout) + "\n")
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", args.host, "python3", "-"],
                            input=bootstrap + REMOTE, text=True, encoding="utf-8")
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
