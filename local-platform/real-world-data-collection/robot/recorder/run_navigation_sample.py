"""Run one operator-authorized passive navigation recording via local recorder API.

Run inside the robot container. Never publishes motion, touches other sessions,
or disables disk protection. Timer belongs to the recorder; this controller only
finalizes its own timed recording with an honest unknown task outcome.
"""
import argparse
import json
from pathlib import Path
import time
import urllib.request


NAV_GROUPS = ['nav_rgb', 'nav_depth', 'calibration', 'base_localization',
              'lidar_imu', 'head_lift', 'nav_control', 'task_metadata']


def request(base, path, body=None):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(base + path, data=data,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=90 if data is not None else 10) as response:
        return json.load(response)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--port', type=int, default=8081)
    p.add_argument('--duration', type=int, default=1200)
    p.add_argument('--report', type=Path, required=True)
    args = p.parse_args()
    if not 10 <= args.duration <= 1200:
        p.error('this bounded sample accepts 10–1200 seconds only')
    base = 'http://127.0.0.1:' + str(args.port)
    state = request(base, '/api/status')
    if state['phase'] not in ('idle', 'done', 'verified', 'verify_failed'):
        raise RuntimeError('recorder busy: ' + state['phase'])
    disk = state.get('disk', {})
    if disk.get('blocked') or disk.get('available_bytes', 0) < 55_000_000_000:
        raise RuntimeError('sample needs 55 GB free and unblocked disk guard')
    request(base, '/api/selection', {'groups': NAV_GROUPS, 'duration_seconds': args.duration})
    request(base, '/api/verify', {})
    deadline = time.monotonic() + 60
    while True:
        state = request(base, '/api/status')
        if state['phase'] != 'verifying':
            break
        if time.monotonic() > deadline:
            raise RuntimeError('verification timeout; no recording started')
        time.sleep(1)
    if state['phase'] != 'verified':
        raise RuntimeError('topic verification failed: ' + json.dumps(state, ensure_ascii=False))
    for name in ('/camera_head_front/color/image_raw/compressed', '/odom'):
        if not any(t['topic'] == name and t.get('status') == 'ok' for t in state['topics']):
            raise RuntimeError('sample requires live topic: ' + name)
    instruction = '导航话题容量测试：被动录制约20分钟，不包含腕部相机及机械臂/夹爪专用话题；本脚本不请求机器人运动，不作为成功导航示范。'
    state = request(base, '/api/record/start', {'name': 'nav_only_capacity',
                    'instruction': instruction, 'steps': [], 'diversity': {}})
    if state['phase'] != 'recording':
        raise RuntimeError('recording failed to start: ' + json.dumps(state, ensure_ascii=False))
    run_id = state['run_id']
    args.report.parent.mkdir(parents=True, exist_ok=True)

    def emit(state, event):
        row = {'event': event, 'run_id': run_id, 'session_dir': state.get('session_dir'),
               'phase': state['phase'], 'recording': state.get('recording'),
               'disk': state.get('disk'), 'selection': state.get('selection'),
               'epoch': time.time()}
        args.report.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps(row, ensure_ascii=False), flush=True)

    emit(state, 'sample_started')
    deadline = time.monotonic() + args.duration
    while state['phase'] == 'recording' and time.monotonic() < deadline:
        time.sleep(min(20, max(0, deadline - time.monotonic())))
        state = request(base, '/api/status')
        if state.get('run_id') != run_id:
            raise RuntimeError('recorder session changed; will not stop another session')
        emit(state, 'sample_progress')
    if state['phase'] in ('recording', 'awaiting_result'):
        state = request(base, '/api/record/stop', {
            'task_result': 'unknown',
            'result_reason': '被动导航话题容量测试，未设置具体导航目标，不能判定任务成功；实际录制时长以录包统计为准。'})
    # A concurrent timer may be closing the bag. Wait, never send process signals.
    for _ in range(45):
        if state['phase'] not in ('stopping', 'packing'):
            break
        time.sleep(1)
        state = request(base, '/api/status')
        if state.get('run_id') != run_id:
            raise RuntimeError('session changed during closing')
    if state['phase'] == 'awaiting_result':
        state = request(base, '/api/record/stop', {'task_result': 'unknown',
                        'result_reason': '被动导航话题容量测试，不评价任务成功。'})
    emit(state, 'sample_completed' if state['phase'] == 'done' else 'sample_needs_review')


if __name__ == '__main__':
    main()
