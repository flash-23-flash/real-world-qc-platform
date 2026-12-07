"""Read-only CPFS -> local verified, resumable copy of two authorized sessions.

Uses existing SSH key/known_hosts. No writes to CPFS or robot and no ROS commands.
Large files are published locally only after a complete SHA256 reread.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import shlex
import stat
import threading
import time
import urllib.request
import subprocess
import paramiko

RUNS = ('rec_20260922_110742_1575c94d', 'realworld_run_20260922_105214_8aa9e716')
REMOTE = '/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-22'
CHUNK = 16 * 1024 * 1024
_connections = threading.local()


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.writing')
    with temp.open('w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush(); os.fsync(f.fileno())
    os.replace(temp, path)


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(4 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def safe_relative(name):
    if not isinstance(name, str) or not name or '\\' in name or ':' in name or '\x00' in name:
        raise ValueError('invalid source path')
    parts = name.split('/')
    if any(p in ('', '.', '..') or p.endswith((' ', '.')) for p in parts):
        raise ValueError('invalid source path component')
    return Path(*parts)


def connection():
    pair = getattr(_connections, 'pair', None)
    if pair and pair.get_transport() and pair.get_transport().is_active():
        return pair
    c = paramiko.SSHClient()
    c.load_host_keys(str(Path.home() / '.ssh/known_hosts'))
    c.connect('8.147.67.185', port=1019, username='flash',
              key_filename=str(Path.home() / '.ssh/id_ed25519'),
              look_for_keys=False, allow_agent=False, timeout=15, auth_timeout=15)
    transport = c.get_transport()
    transport.set_keepalive(20)
    # The developer gateway permits SSH exec but has no SFTP subsystem.
    transport.default_window_size = 32 * 1024 * 1024
    _connections.pair = c
    return c


def close_connection():
    pair = getattr(_connections, 'pair', None)
    if pair:
        pair.close()
        _connections.pair = None


def remote_json(name):
    c = connection()
    script = ('from pathlib import Path; import json; p=Path(' + repr(name) + '); '
              'print(json.dumps({"missing":True}) if not p.is_file() else '
              'p.read_text() if p.stat().st_size<=8*1024*1024 else "{}")')
    i, o, e = c.exec_command('python3 -c ' + shlex.quote(script), timeout=45)
    i.close(); raw = o.read(); error = e.read(); rc = o.channel.recv_exit_status()
    if rc: raise IOError(error.decode(errors='replace'))
    data = json.loads(raw)
    if data.get('missing'): raise FileNotFoundError(name)
    return data


def publish_file(part, target):
    if target.exists():
        raise FileExistsError('refusing to replace existing local file: ' + str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    # Windows rename refuses replacement; on other OS hardlink is no-clobber.
    if os.name == 'nt':
        os.rename(part, target)
    else:
        os.link(part, target)
        part.unlink()


def signed_chunk_urls(run, file_index, count):
    """Signing remains on developer host; credentials never leave that host."""
    script = f'''
import json
from pathlib import Path
from datetime import timedelta
from minio import Minio
v=json.loads(Path('/opt/vln-data/USERS/flash/vln-pipeline/credentials.json').read_text())
c=Minio(v['MINIO_ENDPOINT'],access_key=v['MINIO_ACCESS_KEY'],secret_key=v['MINIO_SECRET_KEY'],secure=str(v.get('MINIO_SECURE','false')).lower() in ('1','true','yes'),region='us-east-1')
prefix='vln-recordings/migration-rescue/20260922_864de2b9/{run}/chunks/{file_index:05d}/'
print(json.dumps([c.presigned_get_object('vln-test',prefix+f'{{i:07d}}',expires=timedelta(hours=6)) for i in range({count})]))
'''
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
                             'new-dev-01', '/opt/vln-data/USERS/flash/vln-pipeline/.venv/bin/python -'],
                            input=script, text=True, capture_output=True, timeout=60, check=True)
    return json.loads(result.stdout)


def copy_chunk(remote_file, part, offset, length, url=None):
    for attempt in range(5):
        try:
            if url:
                h = hashlib.sha256(); written = 0
                with urllib.request.urlopen(url, timeout=60) as source, part.open('r+b', buffering=0) as out:
                    out.seek(offset)
                    for block in iter(lambda: source.read(min(1024*1024, length + 1 - written)), b''):
                        if written + len(block) > length: raise IOError('oversized object')
                        out.write(block); h.update(block); written += len(block)
                    os.fsync(out.fileno())
                if written != length: raise IOError('short object read')
                return offset, length, h.hexdigest()
            c = connection()
            script = ('import sys; f=open(' + repr(remote_file) + ',"rb"); '
                      'f.seek(' + str(offset) + '); left=' + str(length) + '\n'
                      'while left:\n b=f.read(min(left,1024*1024))\n'
                      ' if not b: raise IOError("short source read")\n'
                      ' sys.stdout.buffer.write(b); left-=len(b)\n'
                      'sys.stdout.buffer.flush()\n')
            i, source, error = c.exec_command('python3 -c ' + shlex.quote(script), timeout=60)
            i.close()
            h = hashlib.sha256(); written = 0
            with part.open('r+b', buffering=0) as out:
                out.seek(offset)
                for block in iter(lambda: source.read(1024*1024), b''):
                    out.write(block); h.update(block); written += len(block)
                os.fsync(out.fileno())
            err = error.read(); rc = source.channel.recv_exit_status()
            if rc: raise IOError(err.decode(errors='replace'))
            if written != length:
                raise IOError('short range read')
            return offset, length, h.hexdigest()
        except (OSError, EOFError, paramiko.SSHException):
            close_connection()
            if attempt == 4:
                raise
            time.sleep(min(2 ** attempt, 10))


def copy_session(root, run, workers, report, transport='minio'):
    marker = remote_json(REMOTE + '/' + run + '/MIGRATION_VERIFIED.json')
    inventory = marker['source_inventory']
    encoded = json.dumps(inventory, sort_keys=True, separators=(',', ':')).encode()
    if (marker.get('status') != 'verified' or marker.get('run_id') != run
            or inventory.get('run_id') != run or marker.get('destination') != REMOTE + '/' + run
            or hashlib.sha256(encoded).hexdigest() != marker['source_inventory_sha256']):
        raise ValueError('invalid remote verification marker')
    files = inventory['files']
    file_indices = {item['path']: index for index, item in enumerate(files)}
    if (len({x['path'].casefold() for x in files}) != len(files)
            or sum(x['size'] for x in files) != marker['total_bytes']):
        raise ValueError('duplicate source files or incorrect byte count')
    dest = root / 'raw/ex001_robot7/2026-09-22' / run
    cache = root / '.download-cache' / run
    dest.mkdir(parents=True, exist_ok=True); cache.mkdir(parents=True, exist_ok=True)
    all_done = 0
    for entry in sorted(files, key=lambda x: (x['size'], x['path'])):
        rel = safe_relative(entry['path']); target = dest / rel
        if dest.resolve() not in target.resolve().parents:
            raise ValueError('local path escapes destination')
        if target.exists():
            if target.is_symlink() or target.stat().st_size != entry['size'] or digest(target) != entry['sha256']:
                raise ValueError('existing local file differs; refusing overwrite: ' + str(target))
            all_done += entry['size']; continue
        part = cache / (entry['path'].replace('/', '__') + '.partial')
        receipt = part.with_suffix('.chunks.json')
        if not part.exists():
            if shutil.disk_usage(root).free < entry['size'] + 20 * 1024**3:
                raise OSError('not enough free disk space plus 20 GiB reserve')
            with part.open('xb') as f:
                f.truncate(entry['size'])
        if part.is_symlink() or part.stat().st_size != entry['size']:
            raise ValueError('invalid existing partial file')
        state = json.loads(receipt.read_text()) if receipt.exists() else {
            'source_sha256': entry['sha256'], 'size': entry['size'], 'chunks': {}}
        if state['source_sha256'] != entry['sha256'] or state['size'] != entry['size']:
            raise ValueError('partial file belongs to a different source')
        good = {}
        with part.open('rb') as f:
            for key, previous in state['chunks'].items():
                offset = int(key)
                if offset < 0 or offset % CHUNK or previous['size'] != min(CHUNK, entry['size'] - offset):
                    raise ValueError('invalid chunk receipt')
                f.seek(offset)
                if hashlib.sha256(f.read(previous['size'])).hexdigest() == previous['sha256']:
                    good[key] = previous
        state['chunks'] = good
        done = sum(c['size'] for c in good.values())
        last_report = 0
        urls = signed_chunk_urls(run, file_indices[entry['path']],
                                 (entry['size'] + CHUNK - 1) // CHUNK) if transport == 'minio' else None
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = [pool.submit(copy_chunk, REMOTE + '/' + run + '/' + entry['path'],
                                   part, offset, min(CHUNK, entry['size'] - offset),
                                   urls[offset // CHUNK] if urls else None)
                       for offset in range(0, entry['size'], CHUNK) if str(offset) not in good]
            for future in as_completed(pending):
                offset, length, sha = future.result()
                state['chunks'][str(offset)] = {'size': length, 'sha256': sha}
                done += length
                atomic_json(receipt, state)
                if time.monotonic() - last_report >= 5:
                    report('downloading', run_id=run, path=entry['path'],
                           completed_bytes=all_done + done, total_bytes=marker['total_bytes'])
                    last_report = time.monotonic()
        report('verifying_local_file', run_id=run, path=entry['path'],
               completed_bytes=all_done + done, total_bytes=marker['total_bytes'])
        if digest(part) != entry['sha256']:
            raise ValueError('full local SHA256 mismatch: ' + entry['path'])
        publish_file(part, target)
        all_done += entry['size']
    # Preserve the trusted copy evidence, not fabricated normal replay-ready markers.
    evidence = dest / 'MIGRATION_VERIFIED.json'
    if evidence.exists() and json.loads(evidence.read_text()) != marker:
        raise ValueError('existing verification evidence differs')
    if not evidence.exists(): atomic_json(evidence, marker)
    result = dict(status='verified', run_id=run, source=REMOTE + '/' + run,
                  destination=str(dest), file_count=len(files), total_bytes=all_done,
                  source_inventory_sha256=marker['source_inventory_sha256'],
                  transport=transport,
                  all_file_sha256_verified=True, verified_at=time.time())
    atomic_json(dest / 'LOCAL_COPY_VERIFIED.json', result)
    report('local_copy_complete', **result)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', type=Path, default=Path('D:/vln-recordings'))
    p.add_argument('--workers', type=int, default=4, choices=range(1, 9))
    p.add_argument('--transport', choices=('minio', 'ssh'), default='minio')
    args = p.parse_args()
    root = args.root.resolve(); root.mkdir(parents=True, exist_ok=True)
    def report(event, **fields):
        row = dict(event=event, epoch=time.time(), **fields)
        print(json.dumps(row, ensure_ascii=False), flush=True)
        atomic_json(root / 'download_status.json', row)
    try:
        for run in RUNS:
            deadline = time.monotonic() + 8 * 3600
            while True:
                try:
                    remote_json(REMOTE + '/' + run + '/MIGRATION_VERIFIED.json')
                    break
                except FileNotFoundError:
                    if time.monotonic() > deadline: raise TimeoutError('CPFS publication timeout')
                    report('waiting_for_cpfs_verification', run_id=run)
                    time.sleep(30)
            copy_session(root, run, args.workers, report, args.transport)
        report('both_local_copies_verified', run_ids=list(RUNS))
    except Exception as exc:
        report('error', error_type=type(exc).__name__, error=str(exc), partials_preserved=True)
        raise
    finally:
        close_connection()


if __name__ == '__main__':
    main()
