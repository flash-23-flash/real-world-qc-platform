"""Index the two authorized recordings once verified copies become available.

All writes are to the separate cache; never changes recordings or controls ROS.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

RUNS = ('rec_20260922_110742_1575c94d', 'realworld_run_20260922_105214_8aa9e716')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', type=Path, required=True)
    p.add_argument('--cache', type=Path, required=True)
    p.add_argument('--local-copy', action='store_true')
    p.add_argument('--poll', type=int, default=20)
    a = p.parse_args()
    a.cache.mkdir(parents=True, exist_ok=True)
    lock = a.cache / 'index_watch.started.json'
    with lock.open('x') as f:
        json.dump({'pid': os.getpid(), 'epoch': time.time(), 'runs': RUNS}, f)
    def emit(event, **fields):
        data = {'event': event, 'epoch': time.time(), **fields}
        print(json.dumps(data), flush=True)
        tmp = a.cache / 'watch_status.writing'
        tmp.write_text(json.dumps(data), encoding='utf-8')
        os.replace(tmp, a.cache / 'watch_status.json')
    for run in RUNS:
        marker_name = 'LOCAL_COPY_VERIFIED.json' if a.local_copy else 'MIGRATION_VERIFIED.json'
        marker = a.root / 'raw/ex001_robot7/2026-09-22' / run / marker_name
        while not marker.is_file():
            emit('waiting_for_verified_copy', run_id=run)
            time.sleep(max(5, a.poll))
        data = json.loads(marker.read_text(encoding='utf-8'))
        if data.get('status') != 'verified' or data.get('run_id') != run:
            raise ValueError('unexpected copy verification marker')
        emit('indexing', run_id=run)
        subprocess.run([sys.executable, '-u', str(Path(__file__).with_name('timeline_index.py')),
                        '--root', str(a.root), '--cache', str(a.cache), '--session', run], check=True)
        emit('indexed', run_id=run)
    emit('both_indexed', run_ids=list(RUNS))


if __name__ == '__main__':
    main()
