#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG_DIR="/home/robot/logs/internnav_client_v2"
PORT="${PORT:-8091}"
mkdir -p "${LOG_DIR}"

if curl --noproxy "*" -fsS --max-time 2 "http://127.0.0.1:${PORT}/" >/dev/null 2>&1; then
  echo "Viewer already running: http://0.0.0.0:${PORT}"
  exit 0
fi
if ss -ltn | grep -q ":${PORT}[[:space:]]"; then
  echo "Port ${PORT} is occupied by another service." >&2
  exit 2
fi

STAMP="$(date -u +%Y%m%d_%H%M%S)"
LOG_FILE="${LOG_DIR}/viewer_${PORT}_${STAMP}.log"
PID_FILE="${LOG_DIR}/viewer_${PORT}_${STAMP}.pid"
nohup "${ROOT}/run_viewer.sh" --host 0.0.0.0 --port "${PORT}" \
  >"${LOG_FILE}" 2>&1 &
PID=$!
echo "${PID}" >"${PID_FILE}"

for _ in $(seq 1 30); do
  if curl --noproxy "*" -fsS --max-time 1 "http://127.0.0.1:${PORT}/" >/dev/null 2>&1; then
    echo "Viewer started: http://0.0.0.0:${PORT} pid=${PID}"
    echo "Log: ${LOG_FILE}"
    exit 0
  fi
  sleep 0.5
done

echo "Viewer failed to become healthy; see ${LOG_FILE}" >&2
exit 3
