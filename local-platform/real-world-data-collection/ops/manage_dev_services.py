#!/usr/bin/env python3
"""Per-user background supervisor (no systemd/root needed).

Usage: python manage_dev_services.py start|status|stop --root /path/vln-pipeline
The private root/credentials.json is never served by the replay application.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from pipeline_common import atomic_json, exclusive_lock, now, read_json


def owns(pid, path, root):
    try:
        if isinstance(pid, bool) or int(pid) <= 0:
            return False
        parts = Path(f'/proc/{int(pid)}/cmdline').read_bytes().rstrip(b'\0').split(b'\0')
        script_index = parts.index(os.fsencode(str(path.resolve())))
        if parts[script_index + 1:script_index + 2] != [b'supervise']:
            return False
        arguments = parts[script_index + 2:]
        roots = []
        for index, argument in enumerate(arguments):
            if argument == b'--root':
                if index + 1 >= len(arguments):
                    return False
                roots.append(arguments[index + 1])
            elif argument.startswith(b'--root='):
                roots.append(argument[len(b'--root='):])
        return len(roots) == 1 and roots[0] == os.fsencode(str(root.resolve()))
    except (OSError, ValueError, TypeError):
        return False


def supervise(root):
    state = root / 'state'
    lock = exclusive_lock(state / 'supervisor.lock')
    credentials_path = root / 'credentials.json'
    if credentials_path.stat().st_mode & 0o077:
        raise PermissionError('credentials.json must be mode 600')
    credentials = read_json(credentials_path)
    env = os.environ.copy()
    for key in ('MINIO_ENDPOINT', 'MINIO_ACCESS_KEY', 'MINIO_SECRET_KEY', 'MINIO_SECURE', 'MINIO_REGION', 'MINIO_BUCKET', 'MINIO_PREFIX'):
        if key in credentials:
            env[key] = str(credentials[key])
    env['PYTHONUNBUFFERED'] = '1'
    settings = read_json(root / 'settings.json')
    python = str(root / '.venv/bin/python')
    code = Path(__file__).resolve().parent
    commands = {
        'sync': [python, str(code / 'cpfs_pipeline_worker.py'), '--dest', settings['data_root'],
                 '--state-dir', str(state)],
        'replay': [python, str(code / 'replay_server.py'), '--root', settings['data_root'],
                   '--host', '127.0.0.1', '--port', str(settings.get('replay_port', 8093)),
                   '--pipeline-status', str(state / 'worker_status.json')],
    }
    # Omit ``robot_id`` to scan the shared prefix for every robot.  A single
    # filter is retained for isolated deployments and legacy installations.
    scan_robot = settings.get('scan_robot_id')
    if scan_robot:
        commands['sync'] += ['--robot-id', str(scan_robot)]
    else:
        # Do not let a developer-shell VLN_ROBOT_ID accidentally narrow the
        # shared worker back to one robot.
        env.pop('VLN_ROBOT_ID', None)
    processes = {}
    logs = {}
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    atomic_json(state / 'supervisor.json', {'pid': os.getpid(), 'started_at': now(), 'state': 'starting'})
    try:
        while not stopped:
            for name, command in commands.items():
                process = processes.get(name)
                if process is None or process.poll() is not None:
                    if name in logs:
                        logs[name].close()
                    logs[name] = (root / 'logs' / (name + '.log')).open('ab')
                    processes[name] = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                                        stdout=logs[name], stderr=subprocess.STDOUT, env=env)
            atomic_json(state / 'supervisor.json', {'pid': os.getpid(), 'updated_at': now(), 'state': 'running',
                        'children': {name: {'pid': p.pid, 'exit_code': p.poll()} for name, p in processes.items()}})
            time.sleep(5)
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.terminate()
        for process in processes.values():
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for stream in logs.values():
            stream.close()
        atomic_json(state / 'supervisor.json', {'pid': os.getpid(), 'state': 'stopped', 'updated_at': now()})
        lock.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'stop', 'status', 'supervise'))
    parser.add_argument('--root', type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    for folder in ('state', 'logs'):
        (root / folder).mkdir(parents=True, exist_ok=True)
    status = read_json(root / 'state/supervisor.json', {})
    alive = owns(status.get('pid', -1), Path(__file__), root)
    if args.action == 'supervise':
        supervise(root)
    elif args.action == 'status':
        print(json.dumps({'alive': alive, **status, 'pipeline': read_json(root / 'state/worker_status.json', {})}, indent=2))
    elif args.action == 'stop':
        if alive:
            os.kill(status['pid'], signal.SIGTERM)
            print('STOP_REQUESTED', status['pid'])
        else:
            print('NOT_RUNNING')
    elif alive:
        print('ALREADY_RUNNING', status['pid'])
    else:
        with (root / 'logs/supervisor.log').open('ab') as log:
            child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'supervise', '--root', str(root)],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        time.sleep(1)
        if child.poll() is not None:
            raise RuntimeError('supervisor failed; inspect logs/supervisor.log')
        print('STARTED', child.pid)


if __name__ == '__main__':
    main()
