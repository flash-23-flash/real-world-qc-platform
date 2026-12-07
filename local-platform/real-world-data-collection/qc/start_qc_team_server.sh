#!/usr/bin/env bash
set -eu
QC_TEAM_CODE=/opt/vln-data/USERS/flash/vln-qc-team/release_20261009
QC_TEAM_PYTHON=/opt/vln-workspace/vln-qc-team/.venv/bin/python
cd "$QC_TEAM_CODE"
while true; do
  "$QC_TEAM_PYTHON" -u qc_team_server.py \
    --root /opt/vln-data/USERS/flash/vln-recordings \
    --cache /opt/vln-data/USERS/flash/vln-timeline/cache \
    --qc-root /opt/vln-data/USERS/flash/vln-timeline/qc \
    --annotations-root /opt/vln-data/USERS/flash/vln-timeline/annotations \
    --output-root /opt/vln-data/SHARE/flash/vln-episodes --shared-output \
    --export-date 20261007 \
    --converter "$QC_TEAM_CODE/mcap_to_episode.py" --port 8096 || true
  sleep 5
done
