#!/usr/bin/env bash
set -eo pipefail

CLIENT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Do not reuse the caller's generic CONDA_ROOT: robot shells commonly have
# /opt/xr/py_env activated, whose Pydantic v1 is incompatible with viewer.
if [ -z "${VIEWER_CONDA_ROOT:-}" ]; then
  if [ -f /home/robot/miniforge3/etc/profile.d/conda.sh ]; then
    VIEWER_CONDA_ROOT=/home/robot/miniforge3
  else
    VIEWER_CONDA_ROOT=/opt/xr/turing/user_deploy/miniconda3
  fi
fi
VIEWER_ROOT="${VIEWER_ROOT:-/home/robot/internnav_viewer}"
MAP_ROOT="${MAP_ROOT:-/opt/xr/turing/map_data}"

if [ ! -f "${VIEWER_ROOT}/scripts/server.py" ] \
    && [ -f /opt/xr/turing/user_deploy/internnav_viewer/scripts/server.py ]; then
  VIEWER_ROOT=/opt/xr/turing/user_deploy/internnav_viewer
fi

if [ ! -f "${VIEWER_ROOT}/scripts/server.py" ]; then
  echo "viewer server not found: ${VIEWER_ROOT}/scripts/server.py" >&2
  exit 2
fi

source "${VIEWER_CONDA_ROOT}/etc/profile.d/conda.sh"
conda activate internnav-client-v2

export PYTHONUNBUFFERED=1
export LD_LIBRARY_PATH="${CONDA_PREFIX}/lib:${LD_LIBRARY_PATH:-}"
exec python "${VIEWER_ROOT}/scripts/server.py" --root "${MAP_ROOT}" --scan "$@"
