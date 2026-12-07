#!/usr/bin/env python3
"""Run inside the existing ROS container; idempotently start integrated recorder."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from robot_profile import apply_environment, load_profile  # noqa: E402

# Docker may run this launcher as root while the robot profile lives beside
# the code in /home/<operator>. Never infer that installation from root's HOME.
profile = load_profile(os.environ.get('VLN_PROFILE') or HERE / 'robot_profile.json', require_file=True)
apply_environment(profile)
root = Path(profile['pipeline_root'])
if not root.is_dir():
    # A copied standalone installation commonly keeps this launcher next to
    # the pipeline modules.  Prefer it over a stale profile path.
    root = HERE
host = profile['recorder']['host']
port = int(profile['recorder']['port'])
url = f'http://{host}:{port}'
output = Path(profile['output_root'])
def _rooted(value: str, fallback: Path) -> str:
    candidate = Path(value) if value else fallback
    return str(candidate if candidate.is_absolute() else root / candidate)

config = _rooted(profile['recorder'].get('config', ''), root / 'recorder_integrated/config/rec.conf')
task = _rooted(profile['recorder'].get('task', ''), root / 'recorder_integrated/config/navigation_task.json')
try:
    with urlopen(url + '/api/status', timeout=2) as response:
        status = json.load(response)
    if 'return_worker' not in status:
        raise RuntimeError('port 8081 is occupied by a different service')
    print('RECORDER_ALREADY_RUNNING', url)
except OSError:
    env = os.environ.copy()
    credentials_path = Path(os.environ.get('VLN_CREDENTIALS_FILE', str(root / 'credentials.json')))
    if credentials_path.is_file():
        credentials = json.loads(credentials_path.read_text(encoding='utf-8'))
        env.update({key: str(value) for key, value in credentials.items() if key.startswith('MINIO_')})
    # Python paths are machine-specific too.  Prefer explicit profile/env
    # values, then a venv adjacent to pipeline_root, and finally system
    # Python; never assume the current robot user is ``xr``.
    pipeline_python = profile.get('pipeline_python') or str(root.parent / '.venv/bin/python')
    if not Path(pipeline_python).is_file():
        pipeline_python = '/usr/bin/python3'
    env.update(VLN_PIPELINE_ROOT=str(root), VLN_PIPELINE_PYTHON=pipeline_python,
               VLN_DERIVE_PYTHON=profile.get('derive_python') or '/usr/bin/python3',
               PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    # Optional private dependency overlay, scoped only to the recorder process.
    # Do not repair/replace system ROS packages while robot processes are running.
    recorder_pythonpath = profile['recorder'].get('pythonpath', '')
    if recorder_pythonpath:
        if any(not Path(part).is_dir() for part in recorder_pythonpath.split(os.pathsep)):
            raise RuntimeError('configured recorder Python overlay does not exist')
        env['PYTHONPATH'] = recorder_pythonpath + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    (root / 'logs').mkdir(exist_ok=True)
    command = ['bash', str(root / 'recorder_integrated/scripts/run_web.sh'),
               '--host', host, '--port', str(port), '--output', str(output),
               '--robot-id', profile['robot_id'], '--config', config, '--task', task,
               '--storage', profile['recorder']['storage']]
    if profile['recorder'].get('all_topics'):
        command.append('--all-topics')
    for field in ('reserve_gb','stop_free_gb','resume_free_gb','max_backlog_gb','max_session_gb'):
        command += ['--'+field.replace('_','-'),str(profile['storage_policy'][field])]
    if profile['storage_policy'].get('disk_only'):
        command.append('--disk-only')
    with (root / 'logs/recorder.log').open('ab') as log:
        process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    (root / 'recorder.pid').write_text(str(process.pid) + '\n')
    for _ in range(25):
        if process.poll() is not None:
            raise RuntimeError('recorder startup failed; inspect logs/recorder.log')
        try:
            with urlopen(url + '/api/status', timeout=1) as response:
                status = json.load(response)
            if 'return_worker' in status:
                print('RECORDER_STARTED', url, 'pid=' + str(process.pid))
                break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError('recorder did not become ready within 25 seconds')
