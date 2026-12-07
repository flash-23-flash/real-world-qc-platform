#!/usr/bin/env python3
"""Restore the ordinary worker after the exact targeted repair process exits."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

OP = Path('/opt/vln-workspace/vln-qc-team/repair_stage.6htwbh/deployment_20261013T082510Z-cf724e96')


def identity(pid):
    try:
        path = Path('/proc') / str(pid)
        stat = (path / 'stat').read_text().rsplit(')', 1)[1].split()
        args = [x.decode() for x in (path / 'cmdline').read_bytes().split(b'\0') if x]
        return stat[19], stat[0], args
    except OSError:
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--starttime', required=True)
    args = parser.parse_args()
    script = str(OP.parent / 'retry_queued_target.py')
    while True:
        state = identity(args.pid)
        if not state or state[0] != args.starttime or state[1] == 'Z':
            break
        if script not in state[2]:
            raise RuntimeError('repair PID identity changed')
        time.sleep(5)
    # Only start the normal supervisor when no matching normal worker exists.
    for path in Path('/proc').iterdir():
        if not path.name.isdigit():
            continue
        state = identity(path.name)
        if state and state[1] != 'Z' and str(OP / 'code/qc_conversion_worker.py') in state[2]:
            print(json.dumps({'event': 'normal_worker_already_running', 'pid': int(path.name)}), flush=True)
            return
    sys.path.insert(0, str(OP / 'code'))
    from qc_conversion_worker import worker_lock
    qc = Path('/opt/vln-data/USERS/flash/vln-timeline/qc')
    with worker_lock(qc):
        pass
    with (OP / 'worker.log').open('ab', buffering=0) as log:
        child = subprocess.Popen(['bash', str(OP / 'start_worker.sh')],
            cwd=OP / 'code', env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    print(json.dumps({'event': 'normal_worker_supervisor_started', 'pid': child.pid}), flush=True)


if __name__ == '__main__':
    main()
