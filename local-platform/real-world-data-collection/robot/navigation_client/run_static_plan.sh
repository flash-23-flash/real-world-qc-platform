#!/usr/bin/env bash
set -eo pipefail

CLIENT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -z "${CONDA_ROOT:-}" ]; then
  if [ -f /home/robot/miniforge3/etc/profile.d/conda.sh ]; then
    CONDA_ROOT=/home/robot/miniforge3
  else
    CONDA_ROOT=/opt/xr/turing/user_deploy/miniconda3
  fi
fi
source "${CONDA_ROOT}/etc/profile.d/conda.sh"
conda activate internnav-client-v2
exec python "${CLIENT_ROOT}/static_grid_planner.py" "$@"
