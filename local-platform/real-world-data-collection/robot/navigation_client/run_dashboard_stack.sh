#!/usr/bin/env bash
set -eo pipefail

CLIENT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The MPC tracker uses the robot's ROS Python; Dashboard keeps its conda env.
set +u
source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash
set -u

CONDA_ROOT="${CONDA_ROOT:-/opt/xr/turing/user_deploy/miniconda3}"
source "${CONDA_ROOT}/etc/profile.d/conda.sh"
conda activate internnav-client-v2

python "${CLIENT_ROOT}/mpc_tracker_service.py" &
MPC_PID=$!
"${CLIENT_ROOT}/run_dashboard.sh" "$@" &
DASHBOARD_PID=$!

cleanup() {
  kill "${DASHBOARD_PID}" "${MPC_PID}" 2>/dev/null || true
  wait "${DASHBOARD_PID}" "${MPC_PID}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

set +e
wait -n "${DASHBOARD_PID}" "${MPC_PID}"
STATUS=$?
set -e
exit "${STATUS}"
