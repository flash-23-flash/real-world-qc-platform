#!/usr/bin/env bash
set -Eeuo pipefail
runtime_check=0
runtime_storage=mcap
if [[ "${1:-}" == --check-runtime ]]; then
  runtime_check=1
  runtime_storage="${2:-mcap}"
  if (( $# > 2 )) || [[ "$runtime_storage" != mcap && "$runtime_storage" != sqlite3 ]]; then
    printf 'Usage: run_web.sh --check-runtime [mcap|sqlite3]\n' >&2
    exit 2
  fi
  # The installer also streams this script through bash -s in a ROS container.
  # No code directory exists yet, and preflight never starts the web service.
  ROOT=/
else
  ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fi
export VLN_PIPELINE_ROOT="${VLN_PIPELINE_ROOT:-$(cd "$ROOT/.." && pwd)}"
# Worker may use a MinIO virtualenv; ROS web/derivation use the system interpreter.
export VLN_PIPELINE_PYTHON="${VLN_PIPELINE_PYTHON:-/usr/bin/python3}"

fail() { printf 'Recorder ROS environment: %s\n' "$*" >&2; exit 1; }
source_setup() {
  local setup="$1"
  [[ "$setup" == /* && -f "$setup" && -r "$setup" ]] || \
    fail "setup must be an absolute, readable file: $setup"
  # ROS setup files legitimately reference unset shell variables. Keep error
  # propagation enabled: a broken setup must never launch a partial environment.
  set +u
  trap 'printf "Recorder ROS environment: setup failed: %s\n" "$setup" >&2; exit 1' ERR
  # shellcheck disable=SC1090
  source "$setup" >&2
  trap - ERR
  set -Eeuo pipefail
}

selected_ros_setup=""
selected_robot_setup=none
if [[ -n "${VLN_ROS_SETUP:-}" ]]; then
  selected_ros_setup="$VLN_ROS_SETUP"
  source_setup "$VLN_ROS_SETUP"
elif [[ -n "${ROS_DISTRO:-}" ]]; then
  [[ "$ROS_DISTRO" =~ ^[A-Za-z0-9_-]+$ ]] || fail 'invalid ROS_DISTRO'
  if [[ -f "/opt/ros/$ROS_DISTRO/setup.bash" ]]; then
    selected_ros_setup="/opt/ros/$ROS_DISTRO/setup.bash"
    source_setup "$selected_ros_setup"
  elif ! command -v ros2 >/dev/null 2>&1; then
    fail "ROS_DISTRO=$ROS_DISTRO has no setup file or active ros2; set VLN_ROS_SETUP"
  fi
else
  # Do not silently choose a different distribution on a machine with both
  # Humble and Jazzy. A single installation retains the original auto-setup.
  ros_setups=()
  for setup in /opt/ros/*/setup.bash; do
    [[ -f "$setup" ]] && ros_setups+=("$setup")
  done
  if (( ${#ros_setups[@]} == 1 )); then
    selected_ros_setup="${ros_setups[0]}"
    source_setup "$selected_ros_setup"
  elif (( ${#ros_setups[@]} > 1 )); then
    fail 'multiple ROS distributions found; set VLN_ROS_SETUP or ROS_DISTRO explicitly'
  elif ! command -v ros2 >/dev/null 2>&1; then
    fail 'ROS 2 not found; set VLN_ROS_SETUP to the robot ROS setup.bash'
  fi
fi

# "none" is useful when an existing vendor overlay is already active, or when
# the robot uses a different driver stack. An explicit bad path is an error.
if [[ "${VLN_ROBOT_SETUP:-}" == none ]]; then
  :
elif [[ -n "${VLN_ROBOT_SETUP:-}" ]]; then
  selected_robot_setup="$VLN_ROBOT_SETUP"
  source_setup "$VLN_ROBOT_SETUP"
elif [[ -f /opt/xr/bot/setup.bash ]]; then
  selected_robot_setup=/opt/xr/bot/setup.bash
  source_setup /opt/xr/bot/setup.bash
fi
export PYTHONUNBUFFERED=1
if (( runtime_check )); then
  [[ -n "$selected_ros_setup" ]] || \
    fail 'preflight needs a persistent ROS setup path; set VLN_ROS_SETUP explicitly'
  exec /usr/bin/python3 - "$runtime_storage" "$selected_ros_setup" "$selected_robot_setup" <<'PY'
import importlib.util
import json
import os
import shutil
import sys

def abort(message):
    print("Recorder runtime check: " + message, file=sys.stderr)
    raise SystemExit(1)

if sys.version_info < (3, 10):
    abort("system Python 3.10 or newer is required")
try:
    import rclpy
    import rosbag2_py
    from rclpy.type_support import check_for_type_support
    from rosidl_runtime_py.utilities import get_message
    from std_msgs.msg import String
    from sensor_msgs.msg import CompressedImage
    for name in ("std_msgs/msg/String", "sensor_msgs/msg/CompressedImage"):
        check_for_type_support(get_message(name))
    writers = sorted(rosbag2_py.get_registered_writers())
except Exception as error:
    # Avoid dumping arbitrary module exceptions or inherited environment data.
    abort("ROS Python imports or message/storage type support failed (" + type(error).__name__ + ")")
storage, ros_setup, robot_setup = sys.argv[1:]
if storage not in writers:
    abort("requested rosbag2 writer is unavailable: " + storage)
if not shutil.which("ros2"):
    abort("ros2 executable is not present after sourcing ROS")

def available(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False

print(json.dumps({
    "ok": True,
    "python": sys.executable,
    "python_version": list(sys.version_info[:3]),
    "ros_setup": ros_setup,
    "robot_setup": robot_setup,
    "ros_distro": os.environ.get("ROS_DISTRO", ""),
    "ros_domain_id": os.environ.get("ROS_DOMAIN_ID", ""),
    "rmw_implementation": os.environ.get("RMW_IMPLEMENTATION", ""),
    "uid": os.getuid(), "gid": os.getgid(),
    "storage": storage, "storage_plugins": writers,
    "yaml_available": available("yaml"),
    "venv_available": available("venv"),
    "ensurepip_available": available("ensurepip"),
    "pip_available": available("pip"),
}, sort_keys=True))
PY
fi
exec /usr/bin/python3 "$ROOT/scripts/web_recorder.py" "$@"
