#!/usr/bin/env python3
"""Idle-only deployment of the simplified QC review policy (dry-run by default).

Run on new-dev-01 with --stage /opt/vln-workspace/vln-qc-team/<staging>.
The stage contains the four Python/document files below and
replay_static/qc_workbench.js. No converter, recording, annotation or DB is
modified. Queued tasks remain durable and resume under the new processes.
Exit 3 means a task is running: run again later. --timeout only bounds process
exit/restart health checks (1..60 seconds), never waits for a conversion.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import sys
import time
from datetime import datetime, timezone
import urllib.request
import uuid


WORKSPACE = Path('/opt/vln-workspace/vln-qc-team')
RELEASE = Path('/opt/vln-data/USERS/flash/vln-qc-team/release_20261009')
RUNTIME = WORKSPACE / 'runtime_patch'
OUTPUT = Path('/opt/vln-data/SHARE/flash/vln-episodes')
DB_ROOT = Path('/opt/vln-data/SHARE/flash/.qc_runtime')
FILES = ('qc_store.py', 'qc_workflow.py', 'qc_team_server.py', 'QC_QUICKSTART_zh.md')
STATIC_FILE = 'qc_workbench.js'
SERVICES = {
    'server': ('qc_team_server.py', 'start_qc_team_server.sh'),
    'worker': ('qc_conversion_worker.py', 'start_qc_conversion_worker.sh'),
}


class Busy(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def atomic_json(path, data):
    temp = path.with_name(path.name + '.tmp-' + uuid.uuid4().hex)
    with temp.open('x', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def process(pid):
    path = Path('/proc') / str(pid)
    try:
        tail = (path / 'stat').read_text().rsplit(')', 1)[1].split()
        return {'pid': int(pid), 'starttime': tail[19], 'state': tail[0],
                'ppid': int(tail[1]),
                'argv': [x.decode() for x in (path / 'cmdline').read_bytes().split(b'\0') if x]}
    except (FileNotFoundError, ProcessLookupError):
        return None


def same_process(saved):
    current = process(saved['pid'])
    return current if current and current['starttime'] == saved['starttime'] else None


def signal_checked(saved, sig):
    current = same_process(saved)
    if current is None or current['state'] == 'Z':
        return False
    if current['argv'] != saved['argv']:
        raise RuntimeError('process command changed; refusing signal: ' + str(saved['pid']))
    os.kill(saved['pid'], sig)
    return True


def freeze_checked(saved):
    if not signal_checked(saved, signal.SIGSTOP):
        return
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        current = same_process(saved)
        if current is None or current['state'] in {'T', 't', 'Z'}:
            return
        time.sleep(0.01)
    raise RuntimeError('process did not enter stopped state; refusing maintenance')


def discover(name, missing_ok=False):
    script, launcher = SERVICES[name]
    found = []
    for path in Path('/proc').iterdir():
        if not path.name.isdigit():
            continue
        child = process(int(path.name))
        if not child or child['state'] == 'Z':
            continue
        args = child['argv']
        if script not in args and str(RELEASE / script) not in args:
            continue
        if str(OUTPUT) not in args or '--converter' not in args:
            continue
        if args[args.index('--converter') + 1] != str(RELEASE / 'mcap_to_internnav.py'):
            raise RuntimeError('unexpected converter on service')
        parent = process(child['ppid'])
        if (not parent or str(RELEASE / launcher) not in parent['argv']
                or Path(parent['argv'][0]).name != 'bash'):
            raise RuntimeError('unexpected supervisor for ' + name)
        if Path('/proc', str(child['pid']), 'cwd').resolve() != RELEASE:
            raise RuntimeError('unexpected service working directory')
        found.append({'child': child, 'parent': parent})
    if not found and missing_ok:
        return None
    if len(found) != 1:
        raise RuntimeError(f'expected exactly one {name}; found {len(found)}')
    return found[0]


def active_tasks():
    # No schema writes, journal changes or migrations during deployment.
    with sqlite3.connect('file:' + str(DB_ROOT / 'workflow.sqlite3') + '?mode=ro', uri=True, timeout=2) as con:
        conversions = [dict(zip(('session_id', 'status'), row)) for row in con.execute(
            "SELECT session_id,status FROM jobs WHERE status IN ('running','queued')")]
    with sqlite3.connect('file:' + str(DB_ROOT / 'scan_jobs.sqlite3') + '?mode=ro', uri=True, timeout=2) as con:
        scans = [json.loads(row[0]) for row in con.execute('SELECT body FROM scans')]
    scans = [{'session_id': row['session_id'], 'status': row['status']} for row in scans
             if row.get('status') in {'running', 'queued'}]
    return {'conversions': conversions, 'scans': scans}


def require_idle():
    tasks = active_tasks()
    running = {name: [row for row in rows if row['status'] == 'running']
               for name, rows in tasks.items()}
    if any(running.values()):
        raise Busy(json.dumps(running, ensure_ascii=False))


def terminate_idle_process(saved, timeout):
    # The caller has frozen this exact process and checked the queues while
    # frozen. Never send process-group signals or signal converter children.
    signal_checked(saved, signal.SIGTERM)
    signal_checked(saved, signal.SIGCONT)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = same_process(saved)
        if current is None or current['state'] == 'Z':
            return
        time.sleep(0.1)
    raise RuntimeError('service did not exit; no SIGKILL escalation')


def validate_stage(stage):
    stage = stage.resolve(strict=True)
    if not stage.is_relative_to(WORKSPACE) or stage in {WORKSPACE, RUNTIME}:
        raise ValueError('stage must be a dedicated child directory of ' + str(WORKSPACE))
    if RELEASE.resolve() != RELEASE or RUNTIME.resolve() != RUNTIME:
        raise ValueError('release/runtime roots unexpectedly redirected')
    for relative in (*FILES, 'replay_static/' + STATIC_FILE):
        path = stage / relative
        if not path.is_file() or not path.resolve().is_relative_to(stage):
            raise ValueError('missing or redirected stage file: ' + relative)
        if relative.endswith('.py'):
            compile(path.read_bytes(), str(path), 'exec')
    return stage


def assert_target(path):
    if path.parent not in {RELEASE, RUNTIME} or path.name not in FILES:
        raise ValueError('not an allowlisted deployment target: ' + str(path))
    if path.is_symlink():
        resolved = path.resolve(strict=True)
        if resolved.parent not in {RELEASE, RUNTIME} or resolved.name != path.name:
            raise ValueError('unexpected target symlink: ' + str(path))


def capture_file(path, backup_dir, label):
    assert_target(path)
    result = {'path': str(path), 'exists': path.exists() or path.is_symlink(),
              'link': os.readlink(path) if path.is_symlink() else None}
    if result['exists']:
        copy = backup_dir / (label + '_' + path.name)
        shutil.copy2(path, copy)
        result.update(backup=str(copy), sha256=digest(copy), mode=path.stat().st_mode & 0o777)
    return result


def replace_file(source, target, deployment_id):
    assert_target(target)
    temp = target.with_name(target.name + '.deploy-' + deployment_id)
    shutil.copy2(source, temp)
    if digest(source) != digest(temp):
        raise RuntimeError('copy checksum mismatch')
    os.replace(temp, target)


def replace_link(target, destination, deployment_id):
    temp = target.with_name(target.name + '.deploy-' + deployment_id)
    temp.symlink_to(destination, target_is_directory=Path(destination).is_dir())
    os.replace(temp, target)


def restore_file(saved, deployment_id):
    path = Path(saved['path'])
    # Validate lexical allowlist, not the partly-restored link graph.
    if path.parent not in {RELEASE, RUNTIME} or path.name not in FILES:
        raise ValueError('invalid rollback target')
    if not saved['exists']:
        path.unlink(missing_ok=True)
        return
    temp = path.with_name(path.name + '.restore-' + deployment_id)
    if saved['link'] is not None:
        temp.symlink_to(saved['link'])
    else:
        copy = Path(saved['backup'])
        if digest(copy) != saved['sha256']:
            raise RuntimeError('rollback backup checksum mismatch')
        shutil.copy2(copy, temp)
        temp.chmod(saved['mode'])
    os.replace(temp, path)


def health(expected_js, timeout, manifest, log):
    deadline = time.monotonic() + timeout
    error = None
    while time.monotonic() < deadline:
        try:
            service = discover('server')
            expected_parent = manifest['services_before']['server']['parent']
            if (service['parent']['pid'], service['parent']['starttime']) != (expected_parent['pid'], expected_parent['starttime']):
                raise RuntimeError('server supervisor changed during deployment')
            for route in ('/', '/qc_workbench.js', '/api/qc/workflow'):
                with urllib.request.urlopen('http://127.0.0.1:8096' + route, timeout=3) as response:
                    body = response.read()
                if route.endswith('.js') and hashlib.sha256(body).hexdigest() != expected_js:
                    raise RuntimeError('HTTP JS differs from staged asset')
                if route == '/api/qc/workflow':
                    board = json.loads(body)
                    if 'assignments' not in board or 'summary' not in board:
                        raise RuntimeError('invalid workflow response')
                elif route == '/' and b'<html' not in body.lower():
                    raise RuntimeError('invalid HTML response')
            log('server_healthy', pid=service['child']['pid'])
            return
        except Exception as exc:
            error = str(exc)
            time.sleep(0.2)
    raise RuntimeError('post-deploy health check failed: ' + str(error))


def deploy(stage, timeout):
    require_idle()
    services = {name: discover(name) for name in SERVICES}
    deployment_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    operation = stage / ('deployment_' + deployment_id)
    operation.mkdir()
    backup_dir = operation / 'backups'
    backup_dir.mkdir()
    manifest_path = operation / 'manifest.json'
    static = RELEASE / 'replay_static'
    static_backup = RELEASE / ('replay_static.backup-' + deployment_id)
    new_static = operation / 'replay_static'
    manifest = {'id': deployment_id, 'state': 'preparing', 'created_at': now(),
                'scope': list(FILES) + ['replay_static/' + STATIC_FILE],
                'source_stage': str(stage), 'services_before': services, 'events': [],
                'files': [], 'static': {'path': str(static), 'backup': str(static_backup),
                                       'replacement': str(new_static)}}

    def log(event, **values):
        manifest['events'].append({'at': now(), 'event': event, **values})
        atomic_json(manifest_path, manifest)

    if static.parent != RELEASE or static.name != 'replay_static' or static_backup.exists():
        raise ValueError('invalid or occupied static move target')
    original_static = static.resolve(strict=True)
    if not (original_static.is_relative_to(RELEASE) or original_static.is_relative_to(WORKSPACE)):
        raise ValueError('unexpected static root')
    shutil.copytree(static, new_static, symlinks=False)
    shutil.copy2(stage / 'replay_static' / STATIC_FILE, new_static / STATIC_FILE)
    for name in FILES:
        for label, root in (('runtime', RUNTIME), ('release', RELEASE)):
            manifest['files'].append(capture_file(root / name, backup_dir, label))
    manifest['expected_hashes'] = {name: digest(stage / name) for name in FILES}
    manifest['expected_js'] = digest(new_static / STATIC_FILE)
    log('prepared')
    stopped_parents, frozen_children = [], []
    code_touched = static_moved = False
    try:
        # Pause supervisors, not converters. Freezing the server before the
        # second idle check closes the submission/scanner-start race.
        for item in services.values():
            stopped_parents.append(item['parent'])
            freeze_checked(item['parent'])
        frozen_children.append(services['server']['child'])
        freeze_checked(services['server']['child'])
        require_idle()
        log('server_stopping')
        terminate_idle_process(services['server']['child'], timeout)
        # A worker might have claimed a just-queued job in the gap above.
        # Freeze it and check again; if busy, resume without killing it.
        frozen_children.append(services['worker']['child'])
        freeze_checked(services['worker']['child'])
        require_idle()
        log('worker_stopping')
        terminate_idle_process(services['worker']['child'], timeout)
        log('services_stopped_idle')
        for saved in manifest['files']:
            path = Path(saved['path'])
            if saved['exists'] and (digest(path) != saved['sha256'] or
                    (os.readlink(path) if path.is_symlink() else None) != saved['link']):
                raise RuntimeError('production file changed since backup: ' + str(path))
        code_touched = True
        for name in FILES:
            # Break runtime->release links FIRST; otherwise release->runtime
            # would form a symlink cycle for qc_store/qc_team_server.
            replace_file(stage / name, RUNTIME / name, deployment_id)
            replace_link(RELEASE / name, RUNTIME / name, deployment_id)
        os.rename(static, static_backup)
        static_moved = True
        replace_link(static, new_static, deployment_id)
        for name, expected in manifest['expected_hashes'].items():
            if digest(RELEASE / name) != expected or digest(RUNTIME / name) != expected:
                raise RuntimeError('deployed module hash mismatch')
        manifest['state'] = 'installed'
        log('files_installed')
        # Keep worker paused until server health succeeds so a failed rollout
        # cannot start a new conversion that would prevent safe rollback.
        signal_checked(services['server']['parent'], signal.SIGCONT)
        health(manifest['expected_js'], timeout, manifest, log)
        signal_checked(services['worker']['parent'], signal.SIGCONT)
        deadline = time.monotonic() + timeout
        while True:
            try:
                worker = discover('worker')
                expected_parent = services['worker']['parent']
                if (worker['parent']['pid'], worker['parent']['starttime']) != (expected_parent['pid'], expected_parent['starttime']):
                    raise RuntimeError('worker supervisor changed during deployment')
                if worker['child']['starttime'] == services['worker']['child']['starttime']:
                    raise RuntimeError('old worker still present')
                log('worker_restarted', pid=worker['child']['pid'])
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise RuntimeError('worker restart not observed')
                time.sleep(0.2)
        manifest['state'] = 'committed'
        log('committed')
        return manifest_path
    except Exception as exc:
        log('deployment_error', error=str(exc))
        if code_touched or static_moved:
            # If the now-visible new server accepted a scan, never kill that
            # scanner to achieve rollback. Leave a complete recovery journal.
            try:
                running = {}
                for name in SERVICES:
                    current = discover(name, missing_ok=True)
                    if current is None:
                        continue
                    expected_parent = services[name]['parent']
                    if (current['parent']['pid'], current['parent']['starttime']) != (expected_parent['pid'], expected_parent['starttime']):
                        raise RuntimeError('unexpected new supervisor; manual recovery required')
                    running[name] = current
                    frozen_children.append(running[name]['child'])
                    freeze_checked(running[name]['parent'])
                    freeze_checked(running[name]['child'])
                require_idle()
                for item in running.values():
                    terminate_idle_process(item['child'], timeout)
                if static_moved:
                    if static.is_symlink() and static.resolve() != new_static:
                        raise RuntimeError('static link changed; refusing unsafe rollback')
                    if static.exists() or static.is_symlink():
                        if not static.is_symlink():
                            raise RuntimeError('unexpected real static directory during rollback')
                        static.unlink()
                    os.rename(static_backup, static)
                if code_touched:
                    # Restore release first, then runtime; old reverse links
                    # may be temporarily dangling but no service is running.
                    for saved in reversed(manifest['files']):
                        restore_file(saved, deployment_id)
                manifest['state'] = 'rolled_back'
                log('rolled_back')
            except Exception as rollback_exc:
                manifest['state'] = 'rollback_deferred_do_not_interrupt_active_tasks'
                log('rollback_deferred', error=str(rollback_exc))
        else:
            manifest['state'] = 'busy' if isinstance(exc, Busy) else 'aborted'
            log(manifest['state'])
        raise
    finally:
        original_error = sys.exc_info()[1]
        resume_errors = []
        # One changed/exited PID must not prevent attempts to resume everyone
        # else. Preserve the deployment exception, if any, after cleanup.
        for role, processes in (('child', frozen_children), ('parent', stopped_parents)):
            for saved in processes:
                try:
                    signal_checked(saved, signal.SIGCONT)
                except Exception as resume_exc:
                    resume_errors.append({'role': role, 'pid': saved['pid'], 'error': str(resume_exc)})
        if resume_errors:
            manifest['state_before_resume_failure'] = manifest['state']
            manifest['state'] = 'resume_failed_manual_recovery_required'
            manifest['resume_errors'] = resume_errors
        try:
            log('resume_failed' if resume_errors else 'supervisors_resumed', errors=resume_errors)
        except Exception as log_exc:
            resume_errors.append({'role': 'journal', 'error': str(log_exc)})
            manifest['state'] = 'finalization_failed_manual_recovery_required'
        try:
            print(json.dumps({'manifest': str(manifest_path), 'state': manifest['state'],
                              'resume_errors': resume_errors}, ensure_ascii=False), flush=True)
        except Exception as print_exc:
            resume_errors.append({'role': 'summary', 'error': str(print_exc)})
        if resume_errors:
            message = 'deployment cleanup needs manual recovery: ' + json.dumps(resume_errors, ensure_ascii=False)
            if original_error is None:
                raise RuntimeError(message)
            if hasattr(original_error, 'add_note'):
                original_error.add_note(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', required=True, type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--timeout', type=float, default=20)
    args = parser.parse_args()
    if not 1 <= args.timeout <= 60:
        parser.error('--timeout must be between 1 and 60 seconds')
    try:
        stage = validate_stage(args.stage)
        if not args.apply:
            print(json.dumps({'mode': 'dry-run', 'stage': str(stage), 'active_tasks': active_tasks(),
                              'services': {name: discover(name) for name in SERVICES},
                              'input_hashes': {name: digest(stage / name) for name in FILES},
                              'javascript_hash': digest(stage / 'replay_static' / STATIC_FILE)}, ensure_ascii=False))
            return 0
        deploy(stage, args.timeout)
        return 0
    except Busy as exc:
        print(json.dumps({'state': 'busy', 'error': str(exc), 'action': 'retry when idle; no active task interrupted'}))
        return 3


if __name__ == '__main__':
    raise SystemExit(main())
