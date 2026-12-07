#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "${ROOT}/replay_server.py" \
  --host "${VLN_REPLAY_HOST:-127.0.0.1}" \
  --port "${VLN_REPLAY_PORT:-8093}" \
  --root "${VLN_REPLAY_ROOT:-${VLN_RECORDINGS_DEST:-/opt/vln-data/USERS/flash/vln-recordings}}" \
  "$@"
