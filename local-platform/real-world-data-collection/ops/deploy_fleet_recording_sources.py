#!/usr/bin/env python3
"""Idle-only four-robot source rollout on new-dev-01; read-only dry run by default.

Upload this script and PATCHES to one dedicated workspace stage directory.
--apply creates a new workspace release, never overwrites production files,
and replaces only the three identified service processes. The original launch
scripts, converter, static assets, recording roots and databases stay in place.
No robot recording is started. Exit 3 means a conversion/scan is still busy.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
import uuid

WORKSPACE = Path('/opt/vln-workspace/vln-fleet-sources')
RELEASE = Path('/opt/vln-workspace/vln-qc-team/repair_stage.6htwbh/deployment_20261013T082510Z-cf724e96/code')
SUPERVISOR_ROOT = RELEASE.parent
REPLAY_CODE = Path('/opt/vln-data/USERS/flash/vln-timeline/code')
LEGACY = Path('/opt/vln-data/USERS/flash/vln-recordings')
NEW_ROOT = Path('/opt/vln-data/SHARE/flash/vln-recordings')
CACHE = Path('/opt/vln-data/USERS/flash/vln-timeline/cache')
NEW_CACHE = Path('/opt/vln-workspace/vln-recorders-613-431/timeline-cache')
OLD_ROBOT_ROOT = Path('/opt/vln-data/SHARE/flash/vln-recordings-legacy')
OLD_ROBOT_CACHE = Path('/opt/vln-workspace/vln-recorders-legacy/timeline-cache')
QC = Path('/opt/vln-data/USERS/flash/vln-timeline/qc')
ANNOTATIONS = Path('/opt/vln-data/USERS/flash/vln-timeline/annotations')
OUTPUT = Path('/opt/vln-data/SHARE/flash/vln-episodes')
PYTHON = '/opt/vln-workspace/vln-qc-team/.venv/bin/python'
REPLAY_PYTHON = '/opt/vln-data/USERS/flash/vln-timeline/.venv/bin/python'
PATCHES = ('recording_sources.py', 'timeline_index.py', 'timeline_server.py', 'qc_store.py',
           'qc_workflow.py', 'qc_team_server.py', 'qc_conversion_worker.py')
EXPECTED = {
    'recording_sources.py': '93f02036858aa5aed8554e2cacc610a15e63c12140fe7159c8a02ee69addf558',
    'timeline_index.py': '4bec7ee20337044561fd543e9d793aceb0d8d96145ad8753724a3549103f2242',
    'timeline_server.py': 'ded0d1755c19762f2e1d923580de75bf9f7d4d56c7b92740eb7ca6770826c7fc',
    'qc_store.py': '673093c50fed940f9163eddf7af349cdd6f01c67456fec1b8f59033e107e7a39',
    'qc_workflow.py': '3e2e894a68f86cb3ab311ac9c273305bfcb64fe9ce4609714effee08f55c625f',
    'qc_team_server.py': '5d1f3190ef30f411ae99b5807c98580b65319d74cf81ae9551a0d8590d341d1e',
    'qc_conversion_worker.py': '1847e24bd3cf665d537724904eeda894e1935b7fcbc1aa0a32ffa94b6a8e091b',
}
REPLAY_EXPECTED = {
    'timeline_index.py': '4bec7ee20337044561fd543e9d793aceb0d8d96145ad8753724a3549103f2242',
    'timeline_server.py': '881909294a047a2ecc85e50bd60f2f1c92a4dd029d1afefe1505c23850d164d9',
}
SERVICES = {'replay': ('timeline_server.py', None, '8095'),
            'server': ('qc_team_server.py', 'start_server.sh', '8096'),
            'worker': ('qc_conversion_worker.py', 'start_worker.sh', None)}


class Busy(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def atomic_json(path, value):
    temp = path.with_name(path.name + '.tmp-' + uuid.uuid4().hex)
    with temp.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def proc(pid):
    path = Path('/proc') / str(pid)
    try:
        stat = (path / 'stat').read_text().rsplit(')', 1)[1].split()
        argv = [x.decode() for x in (path / 'cmdline').read_bytes().split(b'\0') if x]
        final_stat = (path / 'stat').read_text().rsplit(')', 1)[1].split()
        if final_stat[19] != stat[19]:
            return None
        return {'pid': int(pid), 'starttime': final_stat[19], 'state': final_stat[0], 'ppid': int(final_stat[1]),
                'argv': argv,
                'cwd': str((path / 'cwd').resolve())}
    except OSError:
        return None


def alive(saved):
    for attempt in range(6):
        current = proc(saved['pid'])
        if not current or current['starttime'] != saved['starttime'] or current['state'] == 'Z':
            return None
        if current['argv'] != saved['argv']:
            # Linux can clear cmdline before publishing EXIT_ZOMBIE. Re-read
            # identity/state briefly; an empty live command is never signalled.
            if not current['argv'] and attempt < 5:
                time.sleep(0.02)
                continue
            raise RuntimeError(f"PID {saved['pid']} command changed; refusing process operation")
        return current


def checked_signal(saved, sig):
    if alive(saved):
        try:
            os.kill(saved['pid'], sig)
        except ProcessLookupError:
            pass  # Exited between identity verification and the signal.


def freeze(saved):
    checked_signal(saved, signal.SIGSTOP)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        current = alive(saved)
        if current is None or current['state'] in {'T', 't'}:
            return
        time.sleep(0.02)
    raise RuntimeError('process did not pause; aborting deployment')


def terminate(saved, timeout):
    checked_signal(saved, signal.SIGTERM)
    checked_signal(saved, signal.SIGCONT)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive(saved):
            return
        time.sleep(0.1)
    raise RuntimeError('process did not exit; no SIGKILL escalation')


def environment(saved):
    # In-memory only for faithful rollback; never log/write arbitrary env vars.
    if not alive(saved):
        raise RuntimeError('process disappeared during environment capture')
    parts = (Path('/proc') / str(saved['pid']) / 'environ').read_bytes().split(b'\0')
    return {item.split(b'=', 1)[0].decode(): item.split(b'=', 1)[1].decode()
            for item in parts if b'=' in item}


def argument(args, name, default=None):
    return args[args.index(name) + 1] if name in args else default


def discover(name):
    script, wrapper, port = SERVICES[name]
    found = []
    for item in Path('/proc').iterdir():
        if not item.name.isdigit():
            continue
        current = proc(item.name)
        if not current or current['state'] == 'Z':
            continue
        args = current['argv']
        if not any(Path(value).name == script for value in args):
            continue
        if port and argument(args, '--port') != port:
            continue
        if argument(args, '--root') != str(LEGACY):
            continue
        if name != 'replay' and argument(args, '--output-root') != str(OUTPUT):
            continue
        if argument(args, '--cache') != str(CACHE):
            raise RuntimeError('unexpected service cache')
        expected_python = REPLAY_PYTHON if name == 'replay' else PYTHON
        if args[0] != expected_python:
            raise RuntimeError('unexpected service interpreter')
        if name == 'replay':
            if argument(args, '--entry') != 'data.html' or argument(args, '--static') != str(REPLAY_CODE / 'replay_static'):
                raise RuntimeError('unexpected replay entry/static root')
            if str(REPLAY_CODE / script) not in args or current['ppid'] != 1:
                raise RuntimeError('unexpected replay launch mechanism')
            parent = None
        else:
            if current['cwd'] != str(RELEASE) or argument(args, '--converter') != str(RELEASE / 'mcap_to_internnav.py'):
                raise RuntimeError('unexpected QC cwd or converter')
            if argument(args, '--qc-root') != str(QC) or argument(args, '--export-date') != '20261007' or '--shared-output' not in args:
                raise RuntimeError('unexpected QC data parameters')
            parent = proc(current['ppid'])
            if not parent or parent['argv'] != ['bash', str(SUPERVISOR_ROOT / wrapper)]:
                raise RuntimeError('unexpected QC supervisor')
            if name == 'server' and argument(args, '--annotations-root') != str(ANNOTATIONS):
                raise RuntimeError('unexpected annotations root')
            if name == 'worker' and argument(args, '--poll-seconds') != '10':
                raise RuntimeError('unexpected worker poll interval')
        found.append({'child': current, 'parent': parent})
    if len(found) != 1:
        raise RuntimeError(f'expected one existing {name} service; found {len(found)}')
    return found[0]


def tasks():
    with sqlite3.connect('file:' + str(QC / 'workflow.sqlite3') + '?mode=ro', uri=True, timeout=3) as con:
        conversions = [dict(zip(('session_id', 'status'), row)) for row in con.execute(
            "SELECT session_id,status FROM jobs WHERE status IN ('running','queued')")]
    with sqlite3.connect('file:' + str(QC / 'scan_jobs.sqlite3') + '?mode=ro', uri=True, timeout=3) as con:
        scans = [json.loads(row[0]) for row in con.execute('SELECT body FROM scans')]
    return {'conversions': conversions, 'scans': [{'session_id': item['session_id'], 'status': item['status']}
            for item in scans if item.get('status') in {'running', 'queued'}]}


def require_idle():
    active = tasks()
    if any(item['status'] == 'running' for rows in active.values() for item in rows):
        raise Busy('A conversion/scan is running; retry later without interruption')
    return active


def validate_stage(value):
    path = Path(value)
    if path.is_symlink() or path.resolve().parent != WORKSPACE.resolve() or not path.name.startswith('multi_root_deploy.'):
        raise ValueError('stage must be a dedicated multi_root_deploy.* direct workspace child')
    path = path.resolve(strict=True)
    for name in PATCHES:
        file = path / name
        if file.is_symlink() or not file.is_file() or file.stat().st_size > 2_000_000:
            raise ValueError('missing/unsafe staged module: ' + name)
        compile(file.read_bytes(), str(file), 'exec')
    return path


def source_snapshot():
    for name, expected in EXPECTED.items():
        if digest(RELEASE / name) != expected:
            raise RuntimeError('production changed since audited baseline: ' + name)
    for name in ('timeline_index.py', 'timeline_server.py'):
        if digest(REPLAY_CODE / name) != REPLAY_EXPECTED[name]:
            raise RuntimeError('replay code changed since audited baseline: ' + name)
    paths = list(RELEASE.glob('*.py'))
    paths.extend(path for path in (RELEASE / 'vendor').rglob('*')
                 if path.is_file() and '__pycache__' not in path.parts and path.suffix in {'.py', '.json'})
    paths.append(RELEASE / 'replay_static/objectnav_categories.json')
    if not (RELEASE / 'vendor/navarena_export_contract.py').is_file():
        raise RuntimeError('missing pinned vendor dependency')
    return {str(path): digest(path) for path in paths}


def fetch(port, endpoint, timeout):
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            f'http://127.0.0.1:{port}{endpoint}', timeout=timeout) as response:
        return json.load(response)


def launch(args, cwd, env, log):
    with open(log, 'ab', buffering=0) as output:
        child = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                 stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        record = proc(child.pid)
        if child.poll() is not None:
            raise RuntimeError('new service exited immediately')
        if record and record['state'] != 'Z' and record['argv'] == args:
            return record
        time.sleep(0.02)
    # Do not guess a PID identity and signal it after an unexpected exec.
    raise RuntimeError('new service argv could not be verified; inspect PID ' + str(child.pid))


def wrapper_child(wrapper, script, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive(wrapper):
            raise RuntimeError('new service supervisor exited')
        for item in Path('/proc').iterdir():
            if item.name.isdigit():
                record = proc(item.name)
                if (record and record['ppid'] == wrapper['pid'] and record['state'] != 'Z'
                        and str(script) in record['argv']):
                    return record
        time.sleep(0.1)
    raise RuntimeError('new service child did not start')


def deploy(stage, timeout):
    require_idle()  # Must happen before any file write or process signal.
    services = {name: discover(name) for name in SERVICES}
    original_env = {name: environment(item['parent'] or item['child']) for name, item in services.items()}
    child_env = {name: environment(item['child']) for name, item in services.items()}
    source_hashes = source_snapshot()
    operation = stage / ('deployment_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8])
    operation.mkdir()
    code = operation / 'code'
    code.mkdir()
    manifest = {'created_at': now(), 'state': 'preparing', 'services_before': services,
                'source_hashes': source_hashes, 'events': [], 'operation': str(operation)}

    def log(event, **fields):
        manifest['events'].append({'at': now(), 'event': event, **fields})
        atomic_json(operation / 'manifest.json', manifest)
        print(json.dumps({'event': event, **fields}), flush=True)

    for spelling, expected in source_hashes.items():
        source = Path(spelling)
        target = code / source.relative_to(RELEASE)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if digest(target) != expected:
            raise RuntimeError('source changed while copying release')
    for name in PATCHES:
        shutil.copy2(stage / name, code / name)
    config_path = operation / 'recording_sources.json'
    atomic_json(config_path, {'schema': 'vln-recording-sources/1', 'legacy_root': str(LEGACY), 'mounts': [
        {'robot': robot, 'path': str(root / 'raw' / robot), 'cache_root': str(cache)}
        for robot, root, cache in (('613', NEW_ROOT, NEW_CACHE), ('431', NEW_ROOT, NEW_CACHE),
                                   ('ex001_robot7', OLD_ROBOT_ROOT, OLD_ROBOT_CACHE),
                                   ('381', OLD_ROBOT_ROOT, OLD_ROBOT_CACHE))]})
    config_path.chmod(0o644)
    base_env = dict(child_env['server'], VLN_RECORDING_SOURCES_CONFIG=str(config_path), PYTHONDONTWRITEBYTECODE='1')
    replay_env = dict(child_env['replay'], VLN_RECORDING_SOURCES_CONFIG=str(config_path), PYTHONDONTWRITEBYTECODE='1')
    # Read-only imports / complete source-ID enumeration before stopping anything.
    expected_ids = None
    for interpreter, env in ((PYTHON, base_env), (REPLAY_PYTHON, replay_env)):
        probe = subprocess.run([interpreter, '-c',
            'import json; import timeline_server,qc_team_server,qc_conversion_worker; '
            'from recording_sources import RecordingSources; '
            f's=RecordingSources({str(LEGACY)!r}); print(json.dumps(sorted(s.sessions())))'],
            cwd=code, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=True, text=True)
        observed = set(json.loads(probe.stdout))
        if expected_ids is not None and observed != expected_ids:
            raise RuntimeError('source enumeration differs between service interpreters')
        expected_ids = observed
    previous_ids = {row['id'] for row in fetch(8096, '/api/timeline/sessions', timeout)['sessions']}
    if not previous_ids.issubset(expected_ids):
        raise RuntimeError('new source registry would hide existing recordings')
    manifest['expected_source_ids'] = sorted(expected_ids)
    manifest['patch_hashes'] = {name: digest(code / name) for name in PATCHES}
    manifest['config'] = str(config_path)
    new_args = {}
    wrappers = {}
    for name, item in services.items():
        args = list(item['child']['argv'])
        script, _, _ = SERVICES[name]
        index = next(i for i, value in enumerate(args) if Path(value).name == script)
        args[index] = str(code / script)
        if name == 'server' and '--static' not in args:
            raise RuntimeError('QC server must retain its explicit existing static directory')
        new_args[name] = args
        if name == 'replay':
            replay_launcher = operation / 'start_replay.sh'
            replay_launcher.write_text('#!/usr/bin/env bash\nset -eu\ncd ' + shlex.quote(str(code)) + '\n'
                + 'export VLN_RECORDING_SOURCES_CONFIG=' + shlex.quote(str(config_path)) + '\n'
                + 'export PYTHONDONTWRITEBYTECODE=1\nexec ' + shlex.join(args) + '\n', encoding='utf-8')
            replay_launcher.chmod(0o700)
            wrappers[name] = replay_launcher
        else:
            wrapper = operation / ('start_' + name + '.sh')
            prefix = ['nice', '-n', '15', 'ionice', '-c', '2', '-n', '7'] if name == 'worker' else []
            wrapper.write_text('#!/usr/bin/env bash\nset -eu\ncd ' + shlex.quote(str(code)) + '\n'
                + 'export VLN_RECORDING_SOURCES_CONFIG=' + shlex.quote(str(config_path)) + '\n'
                + 'export PYTHONDONTWRITEBYTECODE=1\nwhile true; do\n  '
                + shlex.join(prefix + args) + ' || true\n  sleep 5\ndone\n', encoding='utf-8')
            wrapper.chmod(0o700)
            wrappers[name] = wrapper
    log('prepared', source_count=len(expected_ids), previous_count=len(previous_ids))
    frozen, stopped, fresh = [], set(), {}
    try:
        require_idle()
        if source_snapshot() != source_hashes:
            raise RuntimeError('production changed during preparation')
        for item in services.values():
            if item['parent']:
                frozen.append(item['parent'])
                freeze(item['parent'])
        for name in ('server', 'worker'):
            frozen.append(services[name]['child'])
            freeze(services[name]['child'])
            require_idle()  # A racing scan/claim is resumed, never terminated.
        for name in ('worker', 'server', 'replay'):
            stopped.add(name)
            terminate(services[name]['child'], timeout)
        for item in services.values():
            if item['parent']:
                terminate(item['parent'], timeout)
        log('old_services_stopped_idle')
        fresh['replay'] = {'child': launch(new_args['replay'], code, replay_env, operation / 'replay.log'), 'parent': None}
        parent = launch(['bash', str(wrappers['server'])], code, base_env, operation / 'server.log')
        fresh['server'] = {'parent': parent, 'child': None}
        fresh['server']['child'] = wrapper_child(parent, code / 'qc_team_server.py', timeout)
        for port in (8095, 8096):
            deadline = time.monotonic() + timeout
            while True:
                try:
                    if fetch(port, '/api/timeline/health', min(timeout, 5)).get('ok') is not True:
                        raise RuntimeError('unexpected health response')
                    break
                except Exception:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.2)
            rows = fetch(port, '/api/timeline/sessions', timeout)['sessions']
            observed = [item['id'] for item in rows]
            if len(observed) != len(set(observed)) or not expected_ids.issubset(observed):
                raise RuntimeError('new catalog lost or duplicated recordings')
        for name in ('replay', 'server'):
            if environment(fresh[name]['child']).get('VLN_RECORDING_SOURCES_CONFIG') != str(config_path):
                raise RuntimeError('new service source configuration mismatch')
        log('web_health_and_catalog_verified')
        worker_env = dict(child_env['worker'], VLN_RECORDING_SOURCES_CONFIG=str(config_path), PYTHONDONTWRITEBYTECODE='1')
        parent = launch(['bash', str(wrappers['worker'])], code, worker_env, operation / 'worker.log')
        fresh['worker'] = {'parent': parent, 'child': None}
        fresh['worker']['child'] = wrapper_child(parent, code / 'qc_conversion_worker.py', timeout)
        if environment(fresh['worker']['child']).get('VLN_RECORDING_SOURCES_CONFIG') != str(config_path):
            raise RuntimeError('new worker source configuration mismatch')
        manifest.update(state='committed', services_after=fresh, launchers={key: str(value) for key, value in wrappers.items()})
        log('committed')
        return operation / 'manifest.json'
    except Exception as exc:
        manifest['state'] = 'rolling_back'
        log('deployment_error', error=type(exc).__name__ + ': ' + str(exc))
        try:
            require_idle()
            for name, item in fresh.items():
                if item['parent']:
                    freeze(item['parent'])
                    if item['child'] is None:
                        # Supervisor startup failed/timed out. Find any child
                        # by exact parent+script before considering termination.
                        for candidate in Path('/proc').iterdir():
                            record = proc(candidate.name) if candidate.name.isdigit() else None
                            if (record and record['ppid'] == item['parent']['pid'] and record['state'] != 'Z'
                                    and str(code / SERVICES[name][0]) in record['argv']):
                                item['child'] = record
            for item in fresh.values():
                if item['child']:
                    freeze(item['child'])
            require_idle()
            for item in fresh.values():
                if item['child']:
                    terminate(item['child'], timeout)
                if item['parent']:
                    terminate(item['parent'], timeout)
            for name, item in services.items():
                if name not in stopped:
                    continue
                original = item['parent'] or item['child']
                if item['parent'] and alive(item['parent']):
                    checked_signal(item['parent'], signal.SIGCONT)
                elif alive(item['child']):
                    checked_signal(item['child'], signal.SIGCONT)
                else:
                    launch(original['argv'], original['cwd'], original_env[name], operation / ('rollback_' + name + '.log'))
            manifest['state'] = 'rolled_back_original_launchers'
            log('rollback_complete')
        except Exception as recovery:
            manifest['state'] = 'rollback_deferred_do_not_interrupt_active_tasks'
            log('rollback_deferred', error=type(recovery).__name__ + ': ' + str(recovery))
            for item in fresh.values():
                for key in ('child', 'parent'):
                    if item.get(key):
                        checked_signal(item[key], signal.SIGCONT)
        finally:
            for saved in frozen:
                checked_signal(saved, signal.SIGCONT)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--timeout', type=int, default=180)
    args = parser.parse_args()
    if not 1 <= args.timeout <= 180:
        parser.error('--timeout must be 1..180 seconds')
    stage = validate_stage(args.stage)
    if not args.apply:
        services = {name: discover(name) for name in SERVICES}
        snapshot = source_snapshot()
        print(json.dumps({'mode': 'read_only_dry_run', 'services': services, 'tasks': tasks(),
                          'baseline_files': len(snapshot), 'patches': {name: digest(stage / name) for name in PATCHES},
                          'changes': 'new workspace release and service launchers only; existing code/static/state untouched'}, indent=2))
        return
    try:
        print(str(deploy(stage, args.timeout)))
    except Busy as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(3)


if __name__ == '__main__':
    main()
