#!/usr/bin/env bash
# Optional motion test; stop the formal model client before use.
set -eo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash
set -u

exec python3 "${ROOT}/motion_test.py" "$@"
