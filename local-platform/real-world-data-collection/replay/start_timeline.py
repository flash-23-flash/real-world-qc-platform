"""Start the CPFS SSH tunnel or fully local read-only timeline, in foreground.

python start_timeline.py --mode cpfs
python start_timeline.py --mode local --root D:/vln-recordings
No robot connection, ROS publishing, remote installation or source-data changes.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import urllib.request


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode', choices=('cpfs', 'local'), default='cpfs')
    p.add_argument('--root', type=Path, default=Path('D:/vln-recordings'))
    p.add_argument('--ssh-host', default='new-dev-01')
    p.add_argument('--annotations-root', type=Path, default=None,
                   help='separate writable sidecar store; raw recording root remains read-only')
    p.add_argument('--qc-root', type=Path, default=None,
                   help='separate writable QC/report/version sidecar store')
    a = p.parse_args()
    port = 8092 if a.mode == 'cpfs' else 8091
    url = f'http://127.0.0.1:{port}/'
    try:
        with urllib.request.urlopen(url+'api/timeline/health', timeout=3) as r:
            data = json.load(r)
        if not data.get('read_only'):
            raise RuntimeError('Port occupied by an unexpected service; nothing was stopped')
        print('Already running: ' + url)
        return
    except (urllib.error.URLError, TimeoutError):
        pass
    if a.mode == 'cpfs':
        cmd = ['ssh', '-N', '-T', '-o', 'ExitOnForwardFailure=yes', '-o', 'ServerAliveInterval=20',
               '-o', 'ServerAliveCountMax=3', '-L', '127.0.0.1:8092:127.0.0.1:8091', a.ssh_host]
    else:
        if not a.root.is_dir():
            p.error('Local data root does not exist yet')
        cmd = [sys.executable, '-u', str(Path(__file__).with_name('timeline_server.py')),
               '--root', str(a.root), '--cache', str(a.root/'.timeline-cache'), '--port', str(port)]
        if a.annotations_root:
            cmd += ['--annotations-root', str(a.annotations_root)]
        qc_root = a.qc_root or (a.root.parent / (a.root.name + '.qc-sidecar'))
        cmd += ['--qc-root', str(qc_root)]
    print('Open ' + url + ' ; keep this terminal open. Ctrl+C stops this viewer/tunnel only.', flush=True)
    try:
        subprocess.run(cmd, check=True)
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
