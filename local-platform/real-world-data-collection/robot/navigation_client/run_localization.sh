#!/usr/bin/env bash
set -eo pipefail

CLIENT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAP_NAME="${1:-${MAP_NAME:-}}"
if [ -z "${MAP_NAME}" ] && [ -f "${CLIENT_ROOT}/config.yaml" ]; then
  MAP_NAME="$(awk '
    /^localization:/ { in_localization=1; next }
    in_localization && /^[^[:space:]]/ { exit }
    in_localization && $1 == "map_name:" { print $2; exit }
  ' "${CLIENT_ROOT}/config.yaml")"
fi
MAP_NAME="${MAP_NAME:-xuehua_9F}"
MAP_ROOT="${MAP_ROOT:-/opt/xr/turing/map_data}"
MAP_PATH="${MAP_ROOT}/${MAP_NAME}"

if [ ! -f "${MAP_PATH}/3d_map/dense_map.pcd" ] || [ ! -f "${MAP_PATH}/2d_map/map_2d.yaml" ]; then
  echo "Invalid localization map: ${MAP_PATH}" >&2
  exit 2
fi

source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash
set -u

IMU_TOPIC="${IMU_TOPIC:-/livox/imu}"
TOPIC_SAMPLE_TIMEOUT_SECONDS="${TOPIC_SAMPLE_TIMEOUT_SECONDS:-8}"
IMU_WAIT_SECONDS="${IMU_WAIT_SECONDS:-25}"
POSE_WAIT_SECONDS="${POSE_WAIT_SECONDS:-240}"

tracked_pose_ready() {
  timeout "${TOPIC_SAMPLE_TIMEOUT_SECONDS}" ros2 topic echo /tracked_pose --once >/dev/null 2>&1
}

imu_ready() {
  timeout "${TOPIC_SAMPLE_TIMEOUT_SECONDS}" ros2 topic echo "${IMU_TOPIC}" --once >/dev/null 2>&1
}

module_state_snapshot() {
  timeout 3 ros2 topic echo /local_nav/algorith_module_state --once 2>/dev/null || true
}

CURRENT_MAP_FILE="/opt/xr/turing/task_manager/cur_map.json"
if tracked_pose_ready; then
  if [ -f "${CURRENT_MAP_FILE}" ] && ! grep -q "\"current_map\"[[:space:]]*:[[:space:]]*\"${MAP_NAME}\"" "${CURRENT_MAP_FILE}"; then
    echo "Localization is active, but current map is not ${MAP_NAME}; refusing to switch a live localization session." >&2
    exit 3
  fi
  echo "Localization already active on ${MAP_NAME}; skipping duplicate start."
  exit 0
fi

echo "Checking localization IMU input: ${IMU_TOPIC}"
IMU_DEADLINE=$((SECONDS + IMU_WAIT_SECONDS))
while ! imu_ready; do
  if (( SECONDS >= IMU_DEADLINE )); then
    echo "IMU is not ready: ${IMU_TOPIC} produced no sample within about ${IMU_WAIT_SECONDS} seconds." >&2
    echo "Localization was not started. Check the Livox driver and IMU publisher first." >&2
    exit 4
  fi
done
echo "IMU ready: ${IMU_TOPIC} is publishing."

echo "Starting global localization with map: ${MAP_NAME}"
# Clear a stale low-level INITIALIZING state before using the public SDK API.
ros2 service call /local_nav/set_global_local_idle protocol/srv/ServiceTrigger {} || true
RESULT="$(ros2 service call /local_nav/start_global_local protocol/srv/StartGlobalLocal \
  "{map_name: '${MAP_NAME}', use_init_pose: false, init_pose: {position: {x: 0.0, y: 0.0, z: 0.0}, orientation: {x: 0.0, y: 0.0, z: 0.0, w: 1.0}}}")"
echo "${RESULT}"
if ! grep -q "success=True" <<<"${RESULT}"; then
  # This SDK version can time out its synchronous service response while the
  # localization module has actually entered global-relocalization state (4).
  MODULE_STATE="$(module_state_snapshot)"
  if ! grep -q "localization_module_state: 4" <<<"${MODULE_STATE}"; then
    echo "Localization service rejected map ${MAP_NAME}." >&2
    exit 5
  fi
  echo "SDK response timed out, but localization entered global relocalization; waiting for pose."
fi

# BBS may finish near the old 120-second boundary, after which ESKF still needs
# fresh IMU data before /tracked_pose starts. Keep waiting for the actual pose.
POSE_DEADLINE=$((SECONDS + POSE_WAIT_SECONDS))
while (( SECONDS < POSE_DEADLINE )); do
  if tracked_pose_ready; then
    echo "Localization ready: /tracked_pose is publishing on ${MAP_NAME}."
    exit 0
  fi
done

MODULE_STATE="$(module_state_snapshot)"
if ! imu_ready; then
  echo "Localization did not become ready because ${IMU_TOPIC} stopped publishing while waiting." >&2
elif grep -q "localization_module_state: 3" <<<"${MODULE_STATE}"; then
  echo "Localization reports state 3, but /tracked_pose still produced no sample." >&2
  echo "BBS may have succeeded while ESKF pose output remained unavailable; inspect localization logs." >&2
else
  echo "Localization did not produce /tracked_pose within about ${POSE_WAIT_SECONDS} seconds." >&2
  printf '%s\n' "${MODULE_STATE}" >&2
fi
exit 6
