#!/usr/bin/env bash
# Standalone maintenance command; not part of start_robot_stack.sh.
set -eo pipefail

CLIENT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash

export PYTHONPATH="/usr/lib/python3/dist-packages:/opt/ros/jazzy/lib/python3.12/site-packages:${PYTHONPATH:-}"
exec /usr/bin/python3 "${CLIENT_ROOT}/camera_alignment.py" "$@"
