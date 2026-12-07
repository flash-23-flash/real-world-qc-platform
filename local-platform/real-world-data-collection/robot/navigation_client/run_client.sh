#!/usr/bin/env bash
set -eo pipefail

CLIENT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash
set -u

export PYTHONUNBUFFERED=1
export PYTHONPATH="/usr/lib/python3/dist-packages:/opt/ros/jazzy/lib/python3.12/site-packages:${PYTHONPATH:-}"

exec /usr/bin/python3 "${CLIENT_ROOT}/robot_client.py" \
  --config "${CLIENT_ROOT}/config.yaml" \
  "$@"
