#!/usr/bin/env bash
# Host launcher, fixed to this installation. Never starts a ROS recording.
set -euo pipefail
container=ex001_turing-localization-1
uuid=5439-4DD5
target=/mnt/vln-external
device="/dev/disk/by-uuid/$uuid"
if [[ -b "$device" ]]; then
  # Bound only this disk's request size; the USB bridge has reset on large I/O.
  docker exec -u 0 "$container" python3 -c '
import pathlib,subprocess,sys
device=pathlib.Path(sys.argv[1]).resolve()
assert subprocess.check_output(["blkid","-s","UUID","-o","value",str(device)],text=True).strip()==sys.argv[2]
parent=subprocess.check_output(["lsblk","-ndo","PKNAME",str(device)],text=True).strip()
assert parent and "/" not in parent
path=pathlib.Path("/sys/block")/parent/"queue/max_sectors_kb"
path.write_text("32\n")
' "$device" "$uuid"
  docker exec -u 0 "$container" mkdir -p "$target"
  if ! docker exec "$container" mountpoint -q "$target"; then
    docker exec -u 0 "$container" mount -t exfat -o rw,nosuid,nodev,noexec,uid=1000,gid=1000,fmask=0022,dmask=0022 "$device" "$target"
  fi
else
  echo 'External disk is absent. Web UI will open, but recording is blocked.' >&2
fi
# Profile pins the mount and UUID; UI and worker validate before writing.
docker exec "$container" /usr/bin/python3 /home/robot/flash/auto_pipeline/start_record_auto.py
echo 'Recorder: http://127.0.0.1:8081 ; data: /mnt/vln-external/vln-recordings'
if [[ -n "${DISPLAY:-}" ]] && command -v xdg-open >/dev/null 2>&1; then
  xdg-open http://127.0.0.1:8081 >/dev/null 2>&1 &
fi
