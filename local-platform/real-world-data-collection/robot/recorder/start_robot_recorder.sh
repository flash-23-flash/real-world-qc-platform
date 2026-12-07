#!/usr/bin/env bash
set -euo pipefail

# Run on EX001 / robot-7.  This is a data recorder only; it does not publish
# /chassis/cmd_vel.  Keep the existing navigation client and safety stack as
# the only motion publishers.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source /opt/ros/jazzy/setup.bash 2>/dev/null || true
source /opt/xr/bot/setup.bash 2>/dev/null || true

OUTPUT_ROOT="${VLN_RECORD_OUTPUT:-/home/robot/internnav_vln_recordings}"
PORT="${VLN_RECORD_PORT:-8080}"
ROBOT_ID="${VLN_ROBOT_ID:-ex001_robot7}"
UPLOAD_ARGS=()
if [[ "${VLN_RECORD_UPLOAD:-0}" =~ ^(1|true|yes|on)$ ]]; then
  UPLOAD_ARGS+=(--upload)
fi

exec python3 "${ROOT}/vln_record_server.py" \
  --host "${VLN_RECORD_HOST:-0.0.0.0}" \
  --port "${PORT}" \
  --output "${OUTPUT_ROOT}" \
  --robot-id "${ROBOT_ID}" \
  --topics "${VLN_TOPICS_FILE:-${ROOT}/navigation_topics.tsv}" \
  "${UPLOAD_ARGS[@]}"
