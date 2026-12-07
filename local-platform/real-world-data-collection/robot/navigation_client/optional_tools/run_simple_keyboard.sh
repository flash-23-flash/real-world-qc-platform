#!/usr/bin/env bash
# Optional fallback; normal debug teleop is integrated into the 8092 dashboard.
source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash
exec python3 "$(dirname "$0")/simple_keyboard_teleop.py"
