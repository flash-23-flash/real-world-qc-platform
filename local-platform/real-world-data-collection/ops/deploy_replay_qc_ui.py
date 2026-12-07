"""Deploy only the QC replay presentation assets, with backup and rollback.

Does not restart any worker/server or modify QC records and original recordings.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent
STATIC = "/opt/vln-data/USERS/flash/vln-qc-team/release_20261009/replay_static"
REPLAY_STATIC = "/opt/vln-data/USERS/flash/vln-timeline/code/replay_static"
FILES = ("timeline.html", "timeline.css", "timeline.js", "qc_platform.js",
         "qc_workbench.js", "qc_workbench.css", "qc_collaboration.js")

REMOTE = r'''
import base64, hashlib, json, os, pathlib, shutil, tempfile, urllib.request, uuid

static = pathlib.Path(STATIC).resolve(strict=True)
workspace = pathlib.Path('/opt/vln-workspace/vln-qc-team').resolve(strict=True)
if not static.is_relative_to(workspace):
    raise RuntimeError('Unexpected static directory; inspect before deploying: ' + str(static))
targets = {name: (static / name).resolve(strict=True) for name in files}
if any(p.parent != static or not p.is_file() for p in targets.values()):
    raise RuntimeError('Unexpected file/symlink in static payload')
baseline = {name: hashlib.sha256(p.read_bytes()).hexdigest() for name, p in targets.items()}
backup = pathlib.Path(tempfile.mkdtemp(prefix='replay_ui_backup_20261015_', dir=workspace))
prepared, changed = {}, []
try:
    for name, path in targets.items():
        shutil.copy2(path, backup / name)
        tmp = path.with_name(path.name + '.ui-' + uuid.uuid4().hex)
        tmp.write_bytes(base64.b64decode(files[name]))
        os.chmod(tmp, path.stat().st_mode & 0o777)
        prepared[name] = tmp
    for name, path in targets.items():
        if hashlib.sha256(path.read_bytes()).hexdigest() != baseline[name]:
            raise RuntimeError('Concurrent deployment detected: ' + name)
        os.replace(prepared[name], path)
        changed.append(name)
    # Backend may sanitize local links in HTML. Check key presentation markers.
    checks = {'timeline.html': 'id="pause-markers"',
              'timeline.css': '.pause-markers .pause-marker',
              'timeline.js': 'pause-markers',
              'qc_platform.js': 'qc-only-platform',
              'qc_workbench.js': 'qc-auto-scan-state',
              'qc_workbench.css': 'qc-workbench',
              'qc_collaboration.js': 'qc-auto-check-failure'}
    if 'data.html' in files:
        checks['data.html'] = 'id="pause-markers"'
    for name, marker in checks.items():
        if name not in files: continue
        with urllib.request.urlopen('http://127.0.0.1:' + str(BACKEND) + '/' + name, timeout=20) as r:
            body = r.read().decode('utf-8')
        if marker not in body:
            raise RuntimeError('Backend did not serve new asset: ' + name)
    result = {'ok': True, 'static': str(static), 'backup': str(backup),
              'service_restart': False,
              'sha256': {n: hashlib.sha256(p.read_bytes()).hexdigest() for n,p in targets.items()}}
    (backup / 'deployment.json').write_text(json.dumps(result, indent=2))
    print(json.dumps(result))
except BaseException:
    for name in reversed(changed):
        path = targets[name]
        tmp = path.with_name(path.name + '.restore-' + uuid.uuid4().hex)
        shutil.copy2(backup / name, tmp)
        os.replace(tmp, path)
    raise
finally:
    for tmp in prepared.values():
        if tmp.exists(): tmp.unlink()
'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='new-dev-01')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--all-services', action='store_true', help='Sync both QC and read-only replay service assets')
    args = parser.parse_args()
    plans = [(STATIC, FILES, 8096)]
    if args.all_services:
        plans.append((REPLAY_STATIC, ('data.html', 'timeline.js', 'timeline.css'), 8095))
    for static, names, backend in plans:
        files = {n: base64.b64encode((ROOT / 'replay_static' / n).read_bytes()).decode('ascii') for n in names}
        if not args.apply:
            print(json.dumps({'dry_run': True, 'static': static, 'files': list(files)}))
            continue
        bootstrap = 'STATIC = ' + repr(static) + '\nfiles = ' + repr(files) + '\nBACKEND = ' + str(backend) + '\n'
        result = subprocess.run(['ssh', '-o', 'BatchMode=yes', args.host, 'python3', '-'],
                                input=bootstrap + REMOTE, text=True, encoding='utf-8')
        if result.returncode: return result.returncode
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
