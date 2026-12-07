"""Read-only source migration: closed sessions -> existing MinIO staging objects.

Never removes source files, creates robot temporary data, or signals processes.
Run inside the robot container with the existing MinIO Python environment.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import struct
import time
import urllib.request

RUNS = {"realworld_run_20260922_105214_8aa9e716", "rec_20260922_110742_1575c94d",
        "rec_20260922_114527_79abaee5"}
SOURCE = Path('/home/robot/flash/recordings_auto/ex001_robot7/2026-09-22')
CHUNK = 16 * 1024 * 1024
MCAP_MAGIC = b'\x89MCAP0\r\n'


def event(kind, **fields):
    print(json.dumps(dict(event=kind, epoch=time.time(), **fields)), flush=True)


def active_guard(session):
    with urllib.request.urlopen('http://127.0.0.1:8081/api/status', timeout=8) as response:
        status = json.load(response)
    if not isinstance(status, dict):
        raise RuntimeError('Recorder status is not an object')
    selected = status.get('session_dir')
    if (not isinstance(selected, str) or not selected.strip()
            or not Path(selected).is_absolute()):
        raise RuntimeError('Recorder selected path is missing or not absolute')
    selected_path, target = Path(selected).resolve(), session.resolve()
    same_session = selected_path == target
    if not same_session and (selected_path.is_relative_to(target)
                             or status.get('run_id') == session.name):
        raise RuntimeError('Recorder selected path/run identity mismatch')
    # A stopped recorder retains its last selection. Only the newly authorized
    # third recording may use this narrowly defined done-state exception;
    # active/finalizing/error/missing phases are never treated as stopped.
    if same_session and (session.name != 'rec_20260922_114527_79abaee5'
                         or status.get('phase') != 'done'):
        raise RuntimeError('Refusing active or uncertain recorder-selected session')
    if same_session:
        recording = status.get('recording')
        if (status.get('run_id') != 'rec_20260922_114527_79abaee5'
                or status.get('error') != ''
                or (recording is not None and recording is not False)):
            raise RuntimeError('Recorder done-state identity/error/recording flags are inconsistent')
    ep = json.loads((session / 'episode.json').read_text())
    if (ep.get('recording_status') != 'completed' or not (session / 'LOCAL_READY').is_file()
            or ep.get('episode_id') != session.name or ep.get('robot_id') != 'ex001_robot7'):
        raise RuntimeError('Closed-session identity/readiness validation failed')
    if same_session and (not isinstance(ep.get('ended_at'), str) or not ep['ended_at'].strip()):
        raise RuntimeError('Recorder-selected done session has no completed end timestamp')
    closed_mcap_guard(session)


def closed_mcap_guard(session):
    """Verify stopped MCAP header/footer without reading a whole large bag.

    This is a closure guard, not a content checksum; inventory() and the sender
    still hash every byte independently, and receivers re-read the full copy.
    No inventory/hash format fields are changed by this check.
    """
    bag = session / 'raw' / 'bag'
    if (any(p.is_symlink() for p in [bag] + list(bag.parents)) or not bag.is_dir()
            or not (bag / 'metadata.yaml').is_file()):
        raise RuntimeError('Closed bag metadata missing or unsafe')
    files = sorted(bag.glob('*.mcap'))
    if not files:
        raise RuntimeError('No closed MCAP file found')
    for path in files:
        before = signature(path)
        if before['size'] < 45:
            raise RuntimeError('MCAP too short to contain header and closed footer')
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                             | getattr(os, 'O_BINARY', 0))
        with os.fdopen(descriptor, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode)
                    or (opened.st_size, opened.st_mtime_ns, opened.st_ino)
                    != (before['size'], before['mtime_ns'], before['inode'])):
                raise RuntimeError('MCAP identity changed during closure check')
            if stream.read(8) != MCAP_MAGIC:
                raise RuntimeError('MCAP header magic invalid')
            stream.seek(-37, os.SEEK_END)
            footer = stream.read(37)
            op, length, summary_start, summary_offset_start, crc = struct.unpack('<BQQQI', footer[:29])
            if (op != 2 or length != 20 or footer[-8:] != MCAP_MAGIC
                    or not 0 <= summary_start <= before['size'] - 37
                    or not 0 <= summary_offset_start <= before['size'] - 37):
                raise RuntimeError('MCAP is not closed or footer is invalid')
        if before != signature(path):
            raise RuntimeError('MCAP changed during closure check')


def signature(path):
    s = path.lstat()
    if not stat.S_ISREG(s.st_mode):
        raise RuntimeError('Non-regular source file')
    return dict(size=s.st_size, mtime_ns=s.st_mtime_ns, inode=s.st_ino)


def file_paths(session):
    if session.is_symlink() or any(x.is_symlink() for x in session.parents):
        raise RuntimeError('Source ancestor is symlink')
    paths = []
    for path in sorted(session.rglob('*')):
        if path.is_symlink():
            raise RuntimeError('Source contains symlink')
        if path.is_dir():
            continue
        signature(path)
        if path.name in ('MIGRATION_COPY.json', 'MIGRATION_VERIFIED.json'):
            raise RuntimeError('Reserved source marker')
        paths.append(path)
    return paths


def inventory(session):
    active_guard(session)
    rows = []
    for path in file_paths(session):
        before = signature(path)
        h = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(4 * 1024 * 1024), b''):
                h.update(block)
        if before != signature(path):
            raise RuntimeError('Source changed during initial hashing')
        rows.append(dict(path=path.relative_to(session).as_posix(), sha256=h.hexdigest(), **before))
    active_guard(session)
    return dict(schema_version=1, robot_id='ex001_robot7', date='2026-09-22',
                run_id=session.name, source=str(session), chunk_size=CHUNK,
                files=rows, total_bytes=sum(x['size'] for x in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True, choices=sorted(RUNS))
    parser.add_argument('--prefix', required=True)
    parser.add_argument('--credentials', default='/home/robot/flash/auto_pipeline/credentials.json')
    parser.add_argument('--workers', type=int, choices=(1, 2, 3), default=2)
    args = parser.parse_args()
    from minio import Minio
    import urllib3
    prefix = args.prefix.rstrip('/')
    if (not prefix.startswith('vln-recordings/migration-rescue/20260922_')
            or prefix.split('/')[-1] != args.run_id or '..' in prefix.split('/')):
        raise RuntimeError('Invalid dedicated migration prefix')
    credentials = json.loads(Path(args.credentials).read_text())
    secure = str(credentials.get('MINIO_SECURE', 'false')).lower() in ('true', '1', 'yes')
    client = Minio(credentials.get('MINIO_ENDPOINT', 'PRIVATE_NETWORK_HOST:9000'),
                   access_key=credentials['MINIO_ACCESS_KEY'], secret_key=credentials['MINIO_SECRET_KEY'],
                   secure=secure, region='us-east-1',
                   http_client=urllib3.PoolManager(timeout=urllib3.Timeout(connect=30, read=120), retries=False,
                                                   maxsize=args.workers + 2))
    bucket = 'vln-test'

    def put_bytes(key, data, content_type):
        for attempt in range(4):
            try:
                client.put_object(bucket, key, io.BytesIO(data), len(data), content_type=content_type,
                                  part_size=CHUNK, num_parallel_uploads=1)
                return
            except Exception as exc:
                if attempt == 3:
                    raise RuntimeError('MinIO upload failed: ' + type(exc).__name__) from None
                event('retry', key=key, attempt=attempt + 1, error_type=type(exc).__name__)
                time.sleep(2 ** attempt)

    def put_json(key, data):
        put_bytes(key, json.dumps(data, sort_keys=True).encode(), 'application/json')

    session = SOURCE / args.run_id
    event('source_hashing', run_id=args.run_id)
    inv = inventory(session)
    put_json(prefix + '/source_inventory.json', inv)
    event('source_inventory_uploaded', files=len(inv['files']), bytes=inv['total_bytes'], prefix=prefix)
    start = time.monotonic()
    uploaded = 0

    def send_chunk(fi, ci, block):
        key = prefix + f'/chunks/{fi:05d}/{ci:07d}'
        sha = hashlib.sha256(block).hexdigest()
        put_bytes(key, block, 'application/octet-stream')
        descriptor = dict(file_index=fi, chunk_index=ci, offset=ci * CHUNK,
                          size=len(block), sha256=sha, key=key)
        put_json(key + '.json', descriptor)
        return len(block)

    pending = []

    def reap_one():
        nonlocal uploaded
        uploaded += pending.pop(0).result()
        elapsed = time.monotonic() - start
        event('uploaded', run_id=args.run_id, bytes=uploaded, total_bytes=inv['total_bytes'],
              percent=round(uploaded * 100 / inv['total_bytes'], 2),
              mib_s=round(uploaded / 1024**2 / max(elapsed, .001), 2))

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for fi, row in enumerate(inv['files']):
            active_guard(session)
            path = session / row['path']
            expected = {k: row[k] for k in ('size', 'mtime_ns', 'inode')}
            if signature(path) != expected:
                raise RuntimeError('Source changed before transfer')
            h = hashlib.sha256()
            count = 0
            with path.open('rb') as stream:
                while True:
                    # At most workers chunks in flight, plus one block being read.
                    if len(pending) >= args.workers:
                        reap_one()
                    block = stream.read(CHUNK)
                    if not block:
                        break
                    h.update(block)
                    pending.append(pool.submit(send_chunk, fi, count, block))
                    count += 1
            if signature(path) != expected or h.hexdigest() != row['sha256']:
                raise RuntimeError('Source changed during transfer')
        while pending:
            reap_one()
    active_guard(session)
    paths = file_paths(session)
    if [p.relative_to(session).as_posix() for p in paths] != [x['path'] for x in inv['files']]:
        raise RuntimeError('Final source file set changed')
    for path, row in zip(paths, inv['files']):
        if signature(path) != {k: row[k] for k in ('size', 'mtime_ns', 'inode')}:
            raise RuntimeError('Final source signature changed')
    put_json(prefix + '/TRANSFER_COMPLETE.json', dict(source_inventory=inv, completed_epoch=time.time()))
    event('minio_staging_complete_source_untouched', run_id=args.run_id, bytes=uploaded, prefix=prefix)


if __name__ == '__main__':
    main()
