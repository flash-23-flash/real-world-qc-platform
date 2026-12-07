"""Wait for verified CPFS copies and reclaim ONLY the two authorized old runs.

No automatic retry of a failed reclaim or process-close operation. A failure
leaves the verified CPFS copy available and emits a manual-review audit.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

import paramiko

RUNS = ('rec_20260922_110742_1575c94d', 'realworld_run_20260922_105214_8aa9e716')
CPFS = '/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-22'
HERE = Path(__file__).resolve().parent


def emit(kind, **fields):
    print(json.dumps(dict(event=kind, epoch=time.time(), **fields)), flush=True)


def marker_exists(run):
    which = 'second' if run == RUNS[0] else 'first'
    code = f'''
from pathlib import Path
import json
marker=Path({CPFS!r})/{run!r}/'MIGRATION_VERIFIED.json'
log=Path('/opt/vln-data/USERS/flash/vln-pipeline/minio_migration_864de2b9{which}.log')
lines=log.read_text().splitlines() if log.is_file() else []
last=json.loads(lines[-1]) if lines else {{}}
print(marker.is_file() and last.get('status')=='published_verified_raw_copy' and last.get('run_id')=={run!r})
'''
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
                             '-o', 'ServerAliveInterval=20', 'new-dev-01', 'python3 -'],
                            input=code, text=True, capture_output=True, timeout=40, check=True)
    if result.stdout.strip() not in ('True', 'False'):
        raise RuntimeError('Unexpected publication check output')
    return result.stdout.strip() == 'True'


def driver(run, audit, mode):
    cmd = [sys.executable, '-u', str(HERE / 'verify_and_reclaim_session.py'),
           '--run-id', run, '--audit', str(audit), mode]
    result = subprocess.run(cmd, timeout=3600)
    if result.returncode:
        raise RuntimeError('Verification/reclaim refused; no automatic retry: ' + str(audit))
    data = json.loads(audit.read_text(encoding='utf-8'))
    wanted = 'verified_only' if mode == '--verify-only' else 'reclaim_complete'
    if (data.get('status') != wanted or data.get('cpfs_reverified') is not True
            or data.get('run_id') != run or data.get('destination') != CPFS + '/' + run
            or data.get('mode') != ('verify_only' if mode == '--verify-only' else 'apply')):
        raise RuntimeError('Audit does not prove the expected completed step')
    return data


def close_first_export(proof, audit):
    code = (HERE / 'close_verified_old_deriver.py').read_text(encoding='utf-8')
    c = paramiko.SSHClient()
    c.load_host_keys(str(Path.home() / '.ssh/known_hosts'))
    c.connect('PRIVATE_NETWORK_HOST', username='xr', password=os.environ['VLN_ROBOT_PASSWORD'],
              look_for_keys=False, allow_agent=False, timeout=10, auth_timeout=10)
    lines = []
    result = dict(run_id=RUNS[1], returncode=None, stdout='', stderr='',
                  proof_audit_status=proof.get('status'), close_state='not_confirmed')
    try:
        command = 'docker exec -i ex001_turing-localization-1 python3 -c ' + shlex.quote(code) + ' --apply'
        i, o, e = c.exec_command(command, timeout=90)
        i.write(json.dumps(proof)); i.flush(); i.channel.shutdown_write()
        for line in o:
            lines.append(line)
            print(line, end='', flush=True)
        error = e.read().decode(errors='replace')
        rc = o.channel.recv_exit_status()
        result.update(returncode=rc, stderr=error, close_state='confirmed' if rc == 0 else 'refused')
        if rc:
            raise RuntimeError('Old exporter close refused; no automatic retry')
    finally:
        c.close()
        result.update(stdout=''.join(lines), completed_epoch=time.time())
        with audit.open('x', encoding='utf-8') as stream:
            json.dump(result, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-root', required=True, type=Path)
    parser.add_argument('--max-wait-hours', type=float, default=6)
    args = parser.parse_args()
    args.audit_root.mkdir(parents=True, exist_ok=True)
    # Exclusive creation prevents accidentally launching two cleanup controllers.
    lock = args.audit_root / 'controller.started.json'
    with lock.open('x', encoding='utf-8') as f:
        json.dump(dict(pid=os.getpid(), epoch=time.time(), runs=RUNS), f)
    deadline = time.monotonic() + args.max_wait_hours * 3600
    try:
        for run in RUNS:
            while True:
                if time.monotonic() > deadline:
                    raise RuntimeError('Migration wait expired; source retained, manual review needed')
                try:
                    ready = marker_exists(run)
                except (subprocess.SubprocessError, OSError) as exc:
                    emit('publication_check_unavailable', run_id=run, error_type=type(exc).__name__)
                    ready = False
                if ready:
                    break
                emit('waiting_for_verified_cpfs', run_id=run)
                time.sleep(45)
            emit('published_copy_found', run_id=run)
            if run == RUNS[1]:
                proof = driver(run, args.audit_root / 'first_preclose_verification.json', '--verify-only')
                close_first_export(proof, args.audit_root / 'first_old_exporter_close.json')
            audit = args.audit_root / ('second_reclaim.json' if run == RUNS[0] else 'first_reclaim.json')
            driver(run, audit, '--apply')
            emit('session_migrated_and_source_reclaimed', run_id=run, destination=CPFS + '/' + run,
                 audit=str(audit))
        emit('both_completed', runs=RUNS, ros_control_commands_issued=False)
    except Exception as exc:
        emit('manual_review_required', error_type=type(exc).__name__, error=str(exc),
             automatic_reclaim_retry=False)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
