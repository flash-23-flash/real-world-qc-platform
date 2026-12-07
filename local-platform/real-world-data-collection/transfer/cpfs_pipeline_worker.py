#!/usr/bin/env python3
"""Poll authorized robot prefixes; verify CPFS copies; prepare local-web playback."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time

from pipeline_common import atomic_json, error_code, exclusive_lock, minio_client, now, read_json
from prepare_multimodal_replay import playback_files_ready, prepare
from sync_cpfs_session import safe_relative, sync_session
from publish_cpfs_receipt import RemoteProgress, publish_receipt


def prepare_raw_timeline(session, timeline_root, timeout=1800, timeline_python=None, timeline_script=None):
    """Index on the CPFS development machine, never create robot-side videos.

    A production deployment may keep the indexer in a dedicated timeline
    venv, while a small standalone checkout can use this release's script and
    interpreter.  Prefer the explicit paths, then the historical layout, and
    finally the current Python process.
    """
    timeline_root = Path(timeline_root).resolve()
    for explicit in (timeline_python, timeline_script):
        if explicit is not None and not Path(explicit).is_file():
            raise RuntimeError('explicit_timeline_runtime_unavailable')
    python_candidates = ([Path(timeline_python)] if timeline_python else []) + [
        timeline_root / '.venv/bin/python', Path(sys.executable)]
    script_candidates = ([Path(timeline_script)] if timeline_script else []) + [
        timeline_root / 'code/timeline_index.py',
        timeline_root / 'timeline_index.py',
        Path(__file__).with_name('timeline_index.py'),
    ]
    python = next((candidate for candidate in python_candidates if candidate.is_file()), None)
    script = next((candidate for candidate in script_candidates if candidate.is_file()), None)
    if python is None or script is None:
        raise RuntimeError('timeline_runtime_unavailable')
    data_root = Path(session).parents[3]
    command = [str(python), str(script), '--root', str(data_root), '--session', Path(session).name,
               '--cache', str(timeline_root / 'cache')]
    if os.name == 'posix':
        command = ['nice', '-n', '15', *command]
    log_path = timeline_root / 'cache/auto_index.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open('ab') as log:
        subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=timeout)


def completed_keys(client, bucket, prefix, robot_id=None):
    """Yield finalized session keys for one robot or all robots.

    Every recorder writes ``<prefix>/raw/<robot_id>/<date>/<run_id>``.  With
    no filter the shared worker discovers new robot IDs automatically.
    """
    listing_prefix = safe_relative(prefix + '/raw' + (('/' + robot_id) if robot_id else '')).as_posix() + '/'
    for obj in client.list_objects(bucket, prefix=listing_prefix, recursive=True):
        name = obj.object_name
        if name.endswith('/_SUCCESS'):
            key = safe_relative(name[:-len('/_SUCCESS')]).as_posix()
            relative = key[len(prefix) + 1:] if key.startswith(prefix + '/') else ''
            parts = relative.split('/')
            if (len(parts) == 4 and parts[0] == 'raw' and parts[1] and parts[2]
                    and parts[3] and key.startswith(listing_prefix)):
                yield key


class WorkerStatus:
    """Publish an independent heartbeat without changing the active phase.

    All status writes share one lock because atomic_json uses a per-PID temp
    filename. The heartbeat owns a snapshot, not the mutable sessions index.
    """
    def __init__(self, path: Path, poll_seconds: float, interval=15):
        self.path = path
        self.interval = interval
        self.snapshot = {'state': 'starting', 'poll_seconds': poll_seconds,
                         'last_session': None, 'last_error_code': None,
                         'synced_count': 0, 'prepared_count': 0}
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = None

    def update(self, state, key=None, error=None, synced_count=0, prepared_count=0):
        with self.lock:
            self.snapshot.update(state=state, last_session=key, last_error_code=error,
                                 synced_count=synced_count, prepared_count=prepared_count)
            self._write()

    def _write(self):
        self.snapshot['updated_at'] = now()
        atomic_json(self.path, self.snapshot)

    def beat(self):
        with self.lock:
            self._write()

    def start(self):
        self.beat()
        self.thread = threading.Thread(target=self._run, name='pipeline-heartbeat', daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stopped.wait(self.interval):
            try:
                self.beat()
            except OSError as exc:
                print(now(), 'HEARTBEAT_ERROR', error_code(exc), flush=True)

    def close(self):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join(timeout=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dest', type=Path, required=True)
    parser.add_argument('--state-dir', type=Path, required=True)
    parser.add_argument('--robot-id', default=os.environ.get('VLN_ROBOT_ID') or None,
                        help='Optional compatibility filter; omit to discover all robots')
    parser.add_argument('--prefix', default=os.environ.get('MINIO_PREFIX', 'vln-recordings'))
    parser.add_argument('--bucket', default=os.environ.get('MINIO_BUCKET', 'vln-test'))
    parser.add_argument('--poll', type=float, default=8)
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--receipt-private-key', type=Path,
                        default=Path(os.environ.get('VLN_CPFS_RECEIPT_PRIVATE_KEY',
                            str(Path(__file__).resolve().parent.parent / 'keys/cpfs_receipt_ed25519.pem'))))
    parser.add_argument('--timeline-root', type=Path, default=None)
    parser.add_argument('--timeline-python', type=Path, default=None,
                        help='Optional indexer interpreter; defaults to the worker interpreter')
    parser.add_argument('--timeline-script', type=Path, default=None,
                        help='Optional timeline_index.py; defaults to this release')
    args = parser.parse_args()
    args.prefix = args.prefix.strip('/')
    if not args.prefix:
        raise SystemExit('--prefix must not be empty')
    args.dest = args.dest.resolve()
    args.timeline_root = args.timeline_root or args.dest.parent / 'vln-timeline'
    args.state_dir.mkdir(parents=True, exist_ok=True)
    lock_name = hashlib.sha256(str(args.dest).encode()).hexdigest()[:20]
    lock = exclusive_lock(Path(tempfile.gettempdir()) / ('vln-cpfs-' + lock_name + '.lock'))
    client = minio_client()
    index_path = args.state_dir / 'sessions.json'
    records = read_json(index_path, {})
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    status = WorkerStatus(args.state_dir / 'worker_status.json', args.poll)
    def report(state, key=None, error=None):
        status.update(state, key, error,
                      synced_count=sum(bool(r.get('synced')) for r in records.values()),
                      prepared_count=sum(r.get('state') == 'ready' for r in records.values()))
    status.start()
    try:
        while not stopped:
            try:
                report('polling')
                for key in completed_keys(client, args.bucket, args.prefix, args.robot_id):
                    if stopped:
                        break
                    record = records.get(key, {})
                    final = args.dest / key[len(args.prefix) + 1:]
                    if record.get('state') == 'ready' and (final / 'CPFS_READY').is_file() and (
                            record.get('legacy') or record.get('timeline_ready') or playback_files_ready(final)):
                        continue
                    if time.time() < record.get('retry_after_epoch', 0):
                        continue
                    attempts = record.get('attempts', 0) + 1
                    try:
                        report('syncing', key)
                        remote_progress = RemoteProgress(client, args.bucket, key)
                        remote_progress('cpfs_downloading', force=True)
                        final = sync_session(client, args.bucket, key, args.prefix, args.dest, progress=remote_progress)
                        record.update(synced=True, attempts=attempts)
                        manifest = read_json(final / 'manifest.json', {})
                        if manifest.get('contract') == 'vln-raw-first-1':
                            # Source cleanup can proceed after this independently signed
                            # full-file verification, regardless of preview indexing speed.
                            report('verifying_receipt', key)
                            publish_receipt(client, args.bucket, key, args.prefix, args.dest,
                                            args.receipt_private_key, remote_progress)
                            record.update(cpfs_receipt_published=True)
                            records[key] = record
                            atomic_json(index_path, records)
                            report('indexing', key)
                            remote_progress('indexing', force=True)
                            prepare_raw_timeline(final, args.timeline_root,
                                                 timeline_python=args.timeline_python,
                                                 timeline_script=args.timeline_script)
                            record.update(state='ready', ready_at=now(), error_code=None,
                                          legacy=False, timeline_ready=True)
                        else:
                            report('preparing', key)
                            prepared = prepare(final)
                            record.update(state='ready', ready_at=now(), error_code=None,
                                          legacy=prepared.get('state') == 'legacy')
                        remote_progress('ready', force=True)
                        print(now(), 'REPLAY_READY', key, flush=True)
                    except Exception as exc:
                        record.update(state='retry_wait', attempts=attempts, error_code=error_code(exc),
                                      retry_after_epoch=time.time() + min(300, 5 * 2 ** min(attempts, 6)))
                        report('retry_wait', key, error_code(exc))
                        print(now(), 'RETRY', key, error_code(exc), flush=True)
                    records[key] = record
                    atomic_json(index_path, records)
                failures = [(key, record) for key, record in records.items() if record.get('state') == 'retry_wait']
                if failures:
                    report('retry_wait', failures[-1][0], failures[-1][1].get('error_code'))
                else:
                    report('idle')
            except Exception as exc:
                report('discovery_error', error=error_code(exc))
                print(now(), 'DISCOVERY_ERROR', error_code(exc), flush=True)
            if args.once:
                break
            for _ in range(max(1, int(args.poll * 5))):
                if stopped:
                    break
                time.sleep(.2)
    finally:
        status.close()
        try:
            report('stopped')
        finally:
            lock.close()


if __name__ == '__main__':
    main()
