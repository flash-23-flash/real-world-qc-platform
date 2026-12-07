#!/usr/bin/env bash
# Read-only collection for offline local-target projection/obstacle filtering.
set -eo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLIENT_ROOT="$(cd "${ROOT}/.." && pwd)"

source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash
set -u

OUTPUT_ROOT="/home/robot/local_target_filter_data"
DASHBOARD_URL="http://127.0.0.1:8092"
CLIENT_LOG_DIR="/home/robot/logs/internnav_client_v2"
LABEL="capture"
DURATION_S=0
POLL_INTERVAL_S=0.5
CHECK_ONLY=0

usage() {
  cat <<'EOF'
Usage: ./collect_local_target_filter.sh [options]

Collects synchronized, read-only inputs for offline local-target filtering.
It does not publish velocity, trajectory, goal, or navigation commands.

Options:
  --output-root DIR       Output parent (default: /home/robot/local_target_filter_data)
  --dashboard-url URL     8092 backend (default: http://127.0.0.1:8092)
  --client-log-dir DIR    Robot-client JSONL directory
  --label NAME            Short scene label used in the output directory
  --duration-s SECONDS    Stop automatically; 0 means stop with Ctrl+C
  --poll-interval-s SEC   8092 state polling period (default: 0.5)
  --check-only            Validate topics/dashboard and exit without recording
  -h, --help              Show this help

Recommended sequence:
  1. Plan a target in 8092 so /api/plan/latest contains the full raw path.
  2. Start this script before moving or placing an obstacle.
  3. Capture clear, blocked, out-of-FOV and invalid-depth cases separately.
  4. Press Ctrl+C once; the MCAP bag is closed cleanly.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output-root) OUTPUT_ROOT="$2"; shift 2 ;;
    --dashboard-url) DASHBOARD_URL="$2"; shift 2 ;;
    --client-log-dir) CLIENT_LOG_DIR="$2"; shift 2 ;;
    --label) LABEL="$2"; shift 2 ;;
    --duration-s) DURATION_S="$2"; shift 2 ;;
    --poll-interval-s) POLL_INTERVAL_S="$2"; shift 2 ;;
    --check-only) CHECK_ONLY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if ! [[ "${DURATION_S}" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
  echo "--duration-s must be a non-negative number" >&2
  exit 2
fi
if ! [[ "${POLL_INTERVAL_S}" =~ ^[0-9]+([.][0-9]+)?$ ]] || \
    [[ "${POLL_INTERVAL_S}" == "0" ]] || [[ "${POLL_INTERVAL_S}" == "0.0" ]]; then
  echo "--poll-interval-s must be positive" >&2
  exit 2
fi
if ! [[ "${LABEL}" =~ ^[A-Za-z0-9_.-]+$ ]]; then
  echo "--label may contain only letters, numbers, dot, underscore and dash" >&2
  exit 2
fi

STAMP="$(date -u +%Y%m%d_%H%M%S)"
CAPTURE_STARTED_EPOCH="$(date +%s)"
OUTPUT_DIR="${OUTPUT_ROOT}/${STAMP}_${LABEL}"
BAG_DIR="${OUTPUT_DIR}/rosbag"

mapfile -t AVAILABLE_TOPICS < <(ros2 topic list)
declare -A AVAILABLE_SET=()
for topic in "${AVAILABLE_TOPICS[@]}"; do
  AVAILABLE_SET["${topic}"]=1
done

choose_color_topic() {
  local raw_topic="$1"
  local compressed_topic="${raw_topic}/compressed"
  if [[ -n "${AVAILABLE_SET[${compressed_topic}]:-}" ]]; then
    printf '%s' "${compressed_topic}"
  else
    printf '%s' "${raw_topic}"
  fi
}

HEAD_RGB_TOPIC="$(choose_color_topic /camera_head_front/color/image_raw)"
CHASSIS_RGB_TOPIC="$(choose_color_topic /camera_chassis_front/color/image_raw)"

CORE_TOPICS=(
  "${HEAD_RGB_TOPIC}"
  /camera_head_front/color/camera_info
  /camera_head_front/depth/image_raw
  /camera_head_front/depth/camera_info
  "${CHASSIS_RGB_TOPIC}"
  /camera_chassis_front/color/camera_info
  /tracked_pose
  /tf
  /tf_static
)

missing=0
for topic in "${CORE_TOPICS[@]}"; do
  if [[ -z "${AVAILABLE_SET[${topic}]:-}" ]]; then
    echo "MISSING required topic: ${topic}" >&2
    missing=1
  fi
done
if [[ "${missing}" -ne 0 ]]; then
  echo "Collection aborted: start cameras/localization before recording." >&2
  exit 1
fi

SAMPLE_TOPICS=(
  "${HEAD_RGB_TOPIC}"
  /camera_head_front/depth/image_raw
  "${CHASSIS_RGB_TOPIC}"
  /tracked_pose
)
for topic in "${SAMPLE_TOPICS[@]}"; do
  printf 'Checking live sample: %s ... ' "${topic}"
  if timeout 8 ros2 topic echo "${topic}" --once >/dev/null 2>&1; then
    echo "OK"
  else
    echo "NO_DATA" >&2
    echo "Collection aborted: ${topic} exists but produced no sample." >&2
    exit 1
  fi
done

DESIRED_TOPICS=(
  "${HEAD_RGB_TOPIC}"
  /camera_head_front/color/camera_info
  /camera_head_front/depth/image_raw
  /camera_head_front/depth/camera_info
  /camera_head_front/depth_to_color
  /camera_head_front/depth_filter_status
  "${CHASSIS_RGB_TOPIC}"
  /camera_chassis_front/color/camera_info
  /odom
  /tracked_pose
  /tf
  /tf_static
  /joint_states
  /head/joint_states
  /lift/joint_states
  /plan
  /perception_costmap/global_costmap
  /perception_costmap/global_costmap_raw
  /map
  /localization/heart_beat
  /local_nav/system_status
  /trajectory_chunk/odom_from_start_position
  /chassis/cmd_vel
)

TOPICS=()
for topic in "${DESIRED_TOPICS[@]}"; do
  if [[ -n "${AVAILABLE_SET[${topic}]:-}" ]]; then
    TOPICS+=("${topic}")
  else
    echo "Optional topic unavailable, skipping: ${topic}" >&2
  fi
done

echo "Dashboard: ${DASHBOARD_URL}"
echo "Core ROS topics are ready; ${#TOPICS[@]} topics will be recorded."
if [[ "${CHECK_ONLY}" -eq 1 ]]; then
  CHECK_USER="$(id -un 2>/dev/null || printf 'xr')"
  CHECK_DIR="/tmp/local_target_filter_check_${CHECK_USER}"
  python3 "${ROOT}/capture_dashboard_context.py" \
    --dashboard-url "${DASHBOARD_URL}" \
    --output-dir "${CHECK_DIR}" \
    --interval-s 0.2 --timeout-s 1.0 --once --require-raw-plan || {
      echo "CHECK_ONLY failed: 8092 is unavailable or latest plan has no full raw path." >&2
      echo "Plan a target in 8092 and retry." >&2
      exit 1
    }
  echo "CHECK_ONLY passed. No ROS bag was recorded."
  exit 0
fi

mkdir -p "${OUTPUT_DIR}"
python3 "${ROOT}/capture_dashboard_context.py" \
  --dashboard-url "${DASHBOARD_URL}" \
  --output-dir "${OUTPUT_DIR}" \
  --interval-s "${POLL_INTERVAL_S}" \
  --timeout-s 1.0 --once --require-raw-plan || {
    echo "Collection aborted: 8092 is unavailable or latest plan has no full raw path." >&2
    echo "Plan a target in 8092, confirm a non-fallback raw path, then retry." >&2
    exit 1
  }
cp "${CLIENT_ROOT}/config.yaml" "${OUTPUT_DIR}/client_config.yaml"
cp "${CLIENT_ROOT}/camera_alignment/camera_alignment.yaml" \
  "${OUTPUT_DIR}/camera_alignment.yaml"
printf '%s\n' "${AVAILABLE_TOPICS[@]}" > "${OUTPUT_DIR}/topics_at_start.txt"
{
  echo "created_at_utc=${STAMP}"
  echo "label=${LABEL}"
  echo "dashboard_url=${DASHBOARD_URL}"
  echo "duration_s=${DURATION_S}"
  echo "poll_interval_s=${POLL_INTERVAL_S}"
  echo "bag_storage=mcap"
  echo "head_rgb_topic=${HEAD_RGB_TOPIC}"
  echo "chassis_rgb_topic=${CHASSIS_RGB_TOPIC}"
  echo "safe_read_only=true"
} > "${OUTPUT_DIR}/capture.env"

python3 "${ROOT}/capture_dashboard_context.py" \
  --dashboard-url "${DASHBOARD_URL}" \
  --output-dir "${OUTPUT_DIR}" \
  --interval-s "${POLL_INTERVAL_S}" \
  --timeout-s 1.0 &
CONTEXT_PID=$!

# The robot graph contains an unrelated VDB topic advertised with multiple
# types.  A one-second discovery interval limits that unrelated diagnostic to
# at most 1 Hz while still establishing subscriptions promptly. Do not use
# --no-discovery here: this robot's Jazzy rosbag2 records zero messages with it.
ros2 bag record --storage mcap --polling-interval 1000 \
  --output "${BAG_DIR}" --topics "${TOPICS[@]}" &
RECORDER_PID=$!
CLEANED=0

copy_active_client_log() {
  if [[ ! -d "${CLIENT_LOG_DIR}" ]]; then
    return
  fi
  local latest_log
  latest_log="$(find "${CLIENT_LOG_DIR}" -maxdepth 1 -type f \
    -name 'client_navigate_*.jsonl' -newermt "@${CAPTURE_STARTED_EPOCH}" \
    -printf '%T@ %p\n' 2>/dev/null \
    | sort -nr | head -n 1 | cut -d' ' -f2- || true)"
  if [[ -n "${latest_log}" && -f "${latest_log}" ]]; then
    cp "${latest_log}" "${OUTPUT_DIR}/client_navigate.jsonl"
  else
    echo "WARNING: no navigate client JSONL found; visited flags will be reconstructed offline." >&2
  fi
}

cleanup() {
  if [[ "${CLEANED}" -eq 1 ]]; then
    return
  fi
  CLEANED=1
  trap - EXIT INT TERM
  echo "Stopping recorder and finalizing MCAP..."
  # Background jobs inherit SIGINT=ignored from non-interactive Bash on this
  # robot. rosbag2 handles SIGTERM and flushes MCAP plus metadata cleanly.
  kill -TERM "${RECORDER_PID}" 2>/dev/null || true
  wait "${RECORDER_PID}" 2>/dev/null || true
  kill -TERM "${CONTEXT_PID}" 2>/dev/null || true
  wait "${CONTEXT_PID}" 2>/dev/null || true
  copy_active_client_log
  echo "Collection complete: ${OUTPUT_DIR}"
}
trap cleanup EXIT INT TERM HUP

echo "READ-ONLY collection started: ${OUTPUT_DIR}"
echo "No motion or navigation command is published by this script."
if [[ "${DURATION_S}" == "0" || "${DURATION_S}" == "0.0" ]]; then
  echo "Press Ctrl+C once to stop and save."
  wait "${RECORDER_PID}" || true
else
  deadline="$(python3 -c "import time; print(time.monotonic() + float('${DURATION_S}'))")"
  while kill -0 "${RECORDER_PID}" 2>/dev/null; do
    if python3 -c "import time; raise SystemExit(0 if time.monotonic() >= float('${deadline}') else 1)"; then
      break
    fi
    sleep 0.5
  done
fi

cleanup
