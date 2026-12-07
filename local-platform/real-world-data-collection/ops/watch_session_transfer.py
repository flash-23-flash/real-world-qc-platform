#!/usr/bin/env python3
"""Read-only, single-session SSH transfer diary. Never uploads or deletes data.

The existing robot worker owns upload, signed CPFS verification and cleanup.
This observer writes progress and completion evidence on the operator's PC.
SSH password comes from an environment variable, never from a saved config.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import time

import paramiko


def epoch(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError, AttributeError):
        return None


def metrics(snapshot, previous=None):
    status = snapshot.get('return_status', {})
    total = status.get('total_bytes', 0)
    sent = status.get('uploaded_bytes', 0)
    timing = status.get('timing', {})
    marks = timing.get('milestones', {})
    start = epoch(marks.get('upload_phase_started_at'))
    end = epoch(marks.get('upload_completed_observed_at') or status.get('updated_at'))
    average = sent / (end - start) if start is not None and end is not None and end > start else None
    recent = None
    if previous:
        old = previous.get('return_status', {})
        t0, t1 = epoch(old.get('updated_at')), epoch(status.get('updated_at'))
        delta = sent - old.get('uploaded_bytes', 0)
        if (t0 is not None and t1 is not None and t1 > t0 and delta >= 0
                and old.get('state') == status.get('state') == 'uploading'
                and old.get('attempts') == status.get('attempts')):
            recent = delta / (t1 - t0)
    complete = (status.get('state') == 'cleaned' and snapshot.get('receipt_present')
                and snapshot.get('cleanup_state') == 'cleaned'
                and snapshot.get('remaining_payload_files') == [])
    return {
        'total_bytes': total, 'uploaded_bytes': sent,
        'progress_percent': round(100 * sent / total, 2) if total else None,
        'upload_phase_average_bytes_s': average, 'recent_progress_bytes_s': recent,
        'estimated_remaining_upload_s': (total - sent) / average if average and status.get('state') == 'uploading' else None,
        'cleanup_observed_complete': bool(complete),
        'rate_definition': 'SDK progress bytes / elapsed; multipart progress is not a committed backup; upload phase includes source verification',
    }


def remote_code(session):
    return '''import json,os,datetime
from pathlib import Path
p=Path(SESSION)
def read(name):
    path=p/name
    return json.loads(path.read_text()) if path.is_file() else {}
s=read('return_status.json')
e=read('episode.json')
m=read('manifest.json')
j=read('cleanup_journal.json')
v=os.statvfs(p)
remaining=[]
for row in m.get('files',[]):
    rel=Path(row['path'])
    if rel.is_absolute() or '..' in rel.parts:
        raise ValueError('unsafe manifest path')
    if rel.parts[0] in ('raw','derived') and (p/rel).exists():
        remaining.append({'path':str(rel),'bytes':(p/rel).stat().st_size})
print(json.dumps({'observed_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),
 'session_dir':str(p),'return_status':s,
 'episode':{k:e.get(k) for k in ('run_id','robot_id','started_at','ended_at','recording_status','recorded_bytes','task_result')},
 'manifest_files':[{'path':r['path'],'bytes':r['bytes']} for r in m.get('files',[])],
 'receipt_present':(p/'_CPFS_VERIFIED.json').is_file(),
 'cleanup_state':j.get('state'), 'remaining_payload_files':remaining,
 'disk_available_bytes':v.f_bavail*v.f_frsize},ensure_ascii=True))
'''.replace('SESSION', repr(session))


def atomic_json(path, value):
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    temp.replace(path)


def write_report(folder, sample):
    status, info = sample['return_status'], sample['metrics']
    rate = info['upload_phase_average_bytes_s']
    lines = [
        '# 单条录制回传记录', '',
        f"- 记录：`{sample['episode'].get('run_id')}`",
        f"- 采样时间（UTC）：{sample['observed_at']}",
        f"- 当前阶段：`{status.get('state')}`",
        f"- 数据总量：{info['total_bytes']:,} bytes（十进制 {info['total_bytes']/1e9:.3f} GB）",
        f"- 上传进度：{info['uploaded_bytes']:,} bytes；{info['progress_percent']}%",
        f"- 上传阶段平均进度速率：{rate/1e6:.3f} MB/s" if rate else '- 上传平均速率：尚无足够数据',
        f"- MinIO 对象前缀：`{status.get('remote_key', '')}`",
        f"- CPFS 目标：`{status.get('cpfs_destination', '等待独立校验收据确认')}`",
        f"- 机器人剩余空间：{sample['disk_available_bytes']/1e9:.3f} GB",
        f"- 已观察到校验后清理完成：{info['cleanup_observed_complete']}",
        f"- worker 报告删除量：{status.get('deleted_bytes', 0):,} bytes", '',
        '## 时间与校验', '',
        'SDK 进度不等于已提交备份；平均速率包含上传阶段的源文件复验，不是纯网络带宽。',
        '监控仅只读；自动删除由原有 worker 完成，条件是独立 CPFS 签名收据匹配及源文件复验通过。',
        '本目录是进度记录，不是原始录包的本机副本。CPFS 数据通过本机网页访问。', '',
        '```json', json.dumps(status.get('timing', {}), indent=2, ensure_ascii=False), '```', '',
    ]
    temp = folder / 'REPORT.md.tmp'
    temp.write_text('\n'.join(lines), encoding='utf-8')
    temp.replace(folder / 'REPORT.md')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', required=True)
    parser.add_argument('--user', default='xr')
    parser.add_argument('--container', required=True)
    parser.add_argument('--session', required=True)
    parser.add_argument('--report-dir', type=Path, required=True)
    parser.add_argument('--password-env', default='VLN_MONITOR_SSH_PASSWORD')
    parser.add_argument('--poll', type=float, default=30)
    parser.add_argument('--max-hours', type=float, default=24)
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    secret = os.environ.pop(args.password_env, None)
    if not secret:
        parser.error('SSH password environment variable is required')
    folder = args.report_dir.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    # O_EXCL prevents concurrent writers; a crash lock requires explicit review.
    lock = folder / 'observer.lock'
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    command = 'docker exec ' + shlex.quote(args.container) + ' python3 -c ' + shlex.quote(remote_code(args.session))
    previous = None
    client = None
    deadline = time.monotonic() + args.max_hours * 3600
    try:
        while time.monotonic() < deadline:
            try:
                if client is None:
                    client = paramiko.SSHClient()
                    client.load_system_host_keys()
                    client.connect(args.host, username=args.user, password=secret, timeout=10,
                                   auth_timeout=10, banner_timeout=10, allow_agent=False, look_for_keys=False)
                    client.get_transport().set_keepalive(20)
                _, out, err = client.exec_command(command, timeout=20)
                payload = out.read()
                if out.channel.recv_exit_status() != 0:
                    raise RuntimeError('remote read-only snapshot failed')
                sample = json.loads(payload)
                sample['metrics'] = metrics(sample, previous)
                with (folder / 'progress.jsonl').open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(sample, ensure_ascii=False) + '\n')
                atomic_json(folder / 'latest.json', sample)
                write_report(folder, sample)
                print(sample['observed_at'], sample['return_status'].get('state'), sample['metrics'], flush=True)
                previous = sample
                if sample['metrics']['cleanup_observed_complete']:
                    atomic_json(folder / 'COMPLETED.json', sample)
                    return
                if args.once:
                    return
            except Exception as exc:
                # Exception type only: avoid leaking credentials, endpoints or URLs.
                print(datetime.now(timezone.utc).isoformat(), 'snapshot_retry', type(exc).__name__, flush=True)
                if client:
                    client.close()
                    client = None
                if args.once:
                    raise
            time.sleep(max(args.poll, 10))
        atomic_json(folder / 'OBSERVER_EXPIRED.json', {'at':datetime.now(timezone.utc).isoformat(),
                    'note':'Observer reached its deadline; existing upload worker is unaffected.'})
    finally:
        if client:
            client.close()
        lock.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
