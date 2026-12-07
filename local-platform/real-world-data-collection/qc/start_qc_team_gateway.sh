#!/usr/bin/env bash
set -eu
cd /opt/vln-data/USERS/flash/vln-qc-team/release_20261009
while true; do
  /opt/vln-workspace/vln-qc-team/.venv/bin/python -u qc_share_proxy.py \
    --bind PRIVATE_NETWORK_HOST --port 43194 --upstream-port 8096 \
    --allow-host qc.example.invalid:43194 \
    --allow-net PRIVATE_NETWORK_HOST/16 --allow-net PRIVATE_NETWORK_HOST/32 \
    --allow-net PRIVATE_NETWORK_HOST/32 --allow-egress-ip PUBLIC_EGRESS_IP \
    --allow-egress-ip PUBLIC_EGRESS_IP || true
  sleep 5
done
