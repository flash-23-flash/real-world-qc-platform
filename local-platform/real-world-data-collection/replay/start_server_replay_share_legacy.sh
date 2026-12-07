#!/usr/bin/env bash
# Compatibility for old private-IP bookmarks. Canonical private port is 43193.
set -eu
cd "$(dirname "${BASH_SOURCE[0]}")"
log_dir="${VLN_SHARE_LOG_DIR:-${TMPDIR:-/tmp}/vln-replay-share-${UID}}"
mkdir -p "$log_dir"
exec >>"$log_dir/share18093.stdout.log" 2>>"$log_dir/share18093.stderr.log"
while true; do
  python3 -u replay_share_proxy.py \
    --bind PRIVATE_NETWORK_HOST --port 18093 --upstream-port 8095 \
    --allow-net PRIVATE_NETWORK_HOST/8 \
    --allow-net PRIVATE_NETWORK_HOST/12 --allow-net PRIVATE_NETWORK_HOST/16 || true
  printf 'Legacy gateway exited; retrying in 5 seconds.\n' >&2
  sleep 5
done
