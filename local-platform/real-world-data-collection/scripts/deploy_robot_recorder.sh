#!/usr/bin/env bash
# Install from a complete checkout; never pipe unreviewed network code to root.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
command -v python3 >/dev/null || { echo 'Python 3.10+ is required.' >&2; exit 1; }
exec python3 -B "$ROOT/ops/robot_deploy.py" "$@"
