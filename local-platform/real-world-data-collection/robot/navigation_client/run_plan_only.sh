#!/usr/bin/env bash
set -eo pipefail

CLIENT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash
set -u

export PYTHONUNBUFFERED=1

# Nav2's generated C type support is linked against the robot image's system
# Python/ROS libraries. Running it through conda can shadow libstdc++ and make
# rosidl_typesupport_c fail to load, so this compute-only helper uses system Python.
exec /usr/bin/python3 "${CLIENT_ROOT}/nav2_plan_only.py" "$@"
