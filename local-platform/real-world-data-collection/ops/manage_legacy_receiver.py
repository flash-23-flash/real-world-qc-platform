#!/usr/bin/env python3
"""Manage only the isolated old/381 CPFS receiver; never touch robot services."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT = Path('/opt/vln-workspace/vln-recorders-legacy')
PIPELINE = Path('/opt/vln-data/USERS/flash/vln-pipeline')
TIMELINE = Path('/opt/vln-data/USERS/flash/vln-timeline')
PYTHON = PIPELINE / '.venv/bin/python'
SELF = ROOT / 'code/manage_legacy_receiver.py'


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(value):
    target = ROOT / 'state/supervisor.json'
    temporary = target.with_name(f'{target.name}.{os.getpid()}.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(dict(value, updated_at_epoch=time.time()), stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(target)


def owns(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        arguments = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        index = arguments.index(os.fsencode(str(SELF)))
        return arguments[index + 1:index + 2] == [b'supervise']
    except (OSError, ValueError):
        return False


def receiver_command():
    return [str(PYTHON), '-u', '-B', str(ROOT / 'code/cpfs_legacy_robot_worker.py'),
            '--state-dir', str(ROOT / 'state'),
            '--timeline-root', str(TIMELINE),
            '--timeline-cache', str(ROOT / 'timeline-cache'),
            '--pipeline-code', str(ROOT / 'code'),
            '--legacy-index', str(ROOT / 'state/audit/legacy-sessions.json'),
            '--credentials-json', str(PIPELINE / 'credentials.json'),
            '--receipt-private-key', str(PIPELINE / 'keys/cpfs_receipt_ed25519.pem'),
            '--receipt-public-key', str(PIPELINE / 'keys/cpfs_receipt_ed25519.pub.pem')]


def supervise():
    import fcntl
    with (ROOT / 'state/supervisor.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stopped = False

        def stop(*_):
            nonlocal stopped
            stopped = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        process = None
        restarts = 0
        try:
            with (ROOT / 'logs/receiver.log').open('ab', buffering=0) as log:
                while not stopped:
                    if process is None or process.poll() is not None:
                        if process is not None:
                            restarts += 1
                        process = subprocess.Popen(receiver_command(), stdin=subprocess.DEVNULL,
                                                   stdout=log, stderr=subprocess.STDOUT)
                    write_status({'pid': os.getpid(), 'state': 'running',
                                  'worker_pid': process.pid, 'worker_exit': process.poll(),
                                  'worker_restarts': restarts})
                    for _ in range(50):
                        if stopped:
                            break
                        time.sleep(.1)
        finally:
            if process is not None and process.poll() is None:
                write_status({'pid': os.getpid(), 'state': 'stopping', 'worker_pid': process.pid})
                process.terminate()
                # Upstream SIGTERM finishes its current transfer/index. Never
                # force-kill a receiver or delete an in-progress staging tree.
                process.wait()
            write_status({'pid': os.getpid(), 'state': 'stopped'})


def stop_existing(status):
    pid = status.get('pid')
    if not owns(pid):
        return True
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not owns(pid):
            return True
        time.sleep(.2)
    print('STOP_PENDING: the current transfer/index will finish; run status before starting again.')
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'status', 'stop', 'restart', 'supervise'))
    args = parser.parse_args(argv)
    if Path(__file__).resolve() != SELF:
        parser.error(f'Install this entrypoint at {SELF}')
    status = read_json(ROOT / 'state/supervisor.json')
    if args.action == 'status':
        status.update(alive=owns(status.get('pid')), receiver=read_json(ROOT / 'state/worker_status.json'))
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0
    if args.action == 'supervise':
        supervise()
        return 0
    if args.action in ('stop', 'restart'):
        if not stop_existing(status):
            return 2
        if args.action == 'stop':
            print('STOPPED')
            return 0
    elif owns(status.get('pid')):
        print('ALREADY_RUNNING', status['pid'])
        return 0
    with (ROOT / 'logs/supervisor.log').open('ab') as log:
        child = subprocess.Popen([str(PYTHON), '-u', '-B', str(SELF), 'supervise'],
                                 stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT, start_new_session=True)
    time.sleep(1)
    if child.poll() is not None:
        raise RuntimeError('Supervisor did not stay running; inspect logs/supervisor.log')
    print('STARTED', child.pid)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
