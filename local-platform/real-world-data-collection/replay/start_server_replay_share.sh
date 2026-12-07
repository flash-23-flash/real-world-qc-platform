#!/usr/bin/env bash
# Only this gateway is supervised here; never stop recorder/sync/QC/backend.
set -eu
cd "$(dirname "${BASH_SOURCE[0]}")"
# Keep diagnostics on the server's local disk. CPFS log reads can lag or fail
# independently of the replay service, hiding newly rejected company sources.
log_dir="${VLN_SHARE_LOG_DIR:-${TMPDIR:-/tmp}/vln-replay-share-${UID}}"
mkdir -p "$log_dir"
exec >>"$log_dir/share43193.stdout.log" 2>>"$log_dir/share43193.stderr.log"
while true; do
  python3 -u replay_share_proxy.py \
    --bind PRIVATE_NETWORK_HOST --port 43193 --upstream-port 8095 \
    --allow-host qc.example.invalid:43193 \
    --allow-net PRIVATE_NETWORK_HOST/8 \
    --allow-net PRIVATE_NETWORK_HOST/12 --allow-net PRIVATE_NETWORK_HOST/16 \
    --allow-egress-ip PUBLIC_EGRESS_IP --allow-egress-ip PUBLIC_EGRESS_IP || true
  printf 'Gateway exited; retrying in 5 seconds.\n' >&2
  sleep 5
done
