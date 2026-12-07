#!/usr/bin/env bash
# Optional data-collection helper; not part of the formal navigation stack.
set -eo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash
set -u

OUTPUT_ROOT="${1:-/home/robot/internnav_bags}"
STAMP="$(date -u +%Y%m%d_%H%M%S)"
OUTPUT="${OUTPUT_ROOT}/teleop_${STAMP}"
mkdir -p "${OUTPUT_ROOT}"

TOPICS=(
  /camera_head_front/color/image_raw
  /camera_head_front/color/camera_info
  /camera_head_front/depth/image_raw
  /camera_head_front/depth/camera_info
  /camera_chest_front/color/image_raw
  /camera_chest_front/color/camera_info
  /camera_chest_front/depth/image_raw
  /camera_chest_front/depth/camera_info
  /camera_chassis_front/color/image_raw
  /camera_chassis_front/color/camera_info
  /camera_chassis_front/depth/image_raw
  /camera_chassis_front/depth/camera_info
  /odom
  /tracked_pose
  /tf
  /tf_static
  /joint_states
  /head/joint_states
  /lift/joint_states
  /livox/lidar
  /livox/imu
  /localization/heart_beat
  /localization/error_code
  /chassis/cmd_vel
  /trajectory_chunk
)

echo "Recording ${#TOPICS[@]} topics to ${OUTPUT}"
ros2 bag record --storage mcap --output "${OUTPUT}" "${TOPICS[@]}" &
RECORDER_PID=$!

cleanup() {
  kill -INT "${RECORDER_PID}" 2>/dev/null || true
  wait "${RECORDER_PID}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Teleop: W/S=+/-0.30 m/s, A/D=+/-0.30 rad/s, Space=stop, Q=save and exit"
python3 "${ROOT}/simple_keyboard_teleop.py" \
  --linear-speed 0.30 --angular-speed 0.30
