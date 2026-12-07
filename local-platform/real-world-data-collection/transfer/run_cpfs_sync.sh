#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source /opt/ros/jazzy/setup.bash 2>/dev/null || true
DERIVE_ARGS=()
if [[ "${VLN_SYNC_DERIVE:-1}" =~ ^(1|true|yes|on)$ ]]; then
  DERIVE_ARGS+=(--derive)
fi
ONCE_ARGS=()
if [[ "${VLN_SYNC_ONCE:-0}" =~ ^(1|true|yes|on)$ ]]; then
  ONCE_ARGS+=(--once)
fi
exec python3 "${ROOT}/sync_cpfs_ready.py" \
  --endpoint "${MINIO_ENDPOINT:?set MINIO_ENDPOINT}" \
  --bucket "${MINIO_BUCKET:-vln-test}" \
  --prefix "${MINIO_PREFIX:-vln-recordings}" \
  --dest "${VLN_RECORDINGS_DEST:-/opt/vln-data/open_data/vln-recordings}" \
  "${DERIVE_ARGS[@]}" \
  "${ONCE_ARGS[@]}"
