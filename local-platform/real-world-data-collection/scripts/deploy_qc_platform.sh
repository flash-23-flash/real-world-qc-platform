#!/usr/bin/env bash
# Install the QC stack for the current Linux user from a checked-out revision.
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ $# != 1 || ! -r "$1" ]]; then
  echo "Usage: scripts/deploy_qc_platform.sh /absolute/path/to/qc.env" >&2
  exit 2
fi
config="$(realpath "$1")"
systemctl --user show-environment >/dev/null
venv="${VLN_QC_VENV:-$repo/.venv-qc}"
python3 -m venv "$venv"
venv="$(realpath "$venv")"
"$venv/bin/python" -m pip install -r "$repo/services/qc/requirements.txt"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$unit_dir"
"$venv/bin/python" - "$venv/bin/python" "$repo/services/qc/run.py" "$config" "$unit_dir" <<'PY'
import os
import sys
import tempfile
from pathlib import Path

def quote(value):
    if any(ord(c)<32 for c in value):
        raise ValueError("invalid path")
    return '"'+value.replace('\\','\\\\').replace('"','\\"').replace('%','%%')+'"'

python, runner, config, directory = sys.argv[1:]
unit = f"""[Unit]
Description=Real-world VLN QC %i
After=network.target

[Service]
Type=simple
EnvironmentFile={quote(config)}
ExecStart={quote(python)} {quote(runner)} %i
Restart=on-failure
RestartSec=5
KillMode=mixed
TimeoutStopSec=infinity
UMask=0027

[Install]
WantedBy=default.target
"""
with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as tmp:
    tmp.write(unit)
os.replace(tmp.name, Path(directory)/"vln-qc@.service")
PY
units=(vln-qc@api vln-qc@worker vln-qc@web vln-qc@analytics vln-qc@indexer)
systemctl --user daemon-reload
systemctl --user enable "${units[@]}"
systemctl --user restart "${units[@]}"
systemctl --user is-active "${units[@]}"
