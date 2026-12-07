#!/usr/bin/env bash
set -eo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash
set -u

exec /usr/bin/python3 "${ROOT}/web_teleop_bridge.py" "$@"
