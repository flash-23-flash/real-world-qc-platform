#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ "${1:-}" = "--start-localization" ]; then
  "${ROOT}/run_localization.sh" "${MAP_NAME:-}" || {
    echo "WARNING: localization did not start; launch command_client_gui.py manually." >&2
  }
fi

"${ROOT}/start_dashboard_8092.sh"
"${ROOT}/start_viewer_8091.sh"

echo "Open http://<robot-ip>:8091; connect the robot, select a map goal, plan, then explicitly execute."
echo "Direct control/debug page: http://<robot-ip>:8092 (includes W/S/A/D web keyboard)."
echo "Map planning requires live map-frame /tracked_pose; use --start-localization when it is absent."
