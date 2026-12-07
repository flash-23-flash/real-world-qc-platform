#!/usr/bin/env bash
set -eu
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
trap 'exit 0' TERM INT
while true; do
  /opt/vln-workspace/vln-qc-team/.venv/bin/python -u qc_analytics_gateway.py \
    --bind PRIVATE_NETWORK_HOST --port 43195 --upstream-port 8096 \
    --qc-url http://qc.example.invalid:43194/ \
    --allow-host qc.example.invalid:43195 \
    --allow-net PRIVATE_NETWORK_HOST/16 --allow-net PRIVATE_NETWORK_HOST/32 \
    --allow-net PRIVATE_NETWORK_HOST/32 --allow-egress-ip PUBLIC_EGRESS_IP \
    --allow-egress-ip PUBLIC_EGRESS_IP || true
  sleep 5
done
