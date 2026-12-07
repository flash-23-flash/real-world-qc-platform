#!/usr/bin/env bash
# Run on robot 381's host. Starts only the recorder web service, not a recording.
# Never repairs, formats, force-mounts, or recursively changes existing data.
set -euo pipefail

container=ex001_turing-localization-1
uuid=886E08806E0868F0
target=/mnt/vln-external
output="$target/vln-recordings"
profile=/home/robot/flash/auto_pipeline/robot_profile.json

# Validate the actual mount in the ROS container's namespace. A findmnt -T
# success alone is NOT sufficient: it can describe the system disk instead.
docker exec -i -u 0 "$container" bash -s -- "$uuid" "$target" "$output" <<'MOUNT_CHECK'
set -euo pipefail
uuid=$1
target=$2
output=$3
device="/dev/disk/by-uuid/$uuid"

fail() { printf 'External disk check failed: %s\n' "$*" >&2; exit 1; }
# Serialize only this launcher's mount checks, preventing two simultaneous
# starts from mounting the same filesystem twice. Never lock ROS itself.
exec 9>/run/vln-381-mount.lock
flock -x -w 10 9 || fail 'another mount check is still running'
[[ "$target" == /mnt/vln-external && "$output" == "$target/vln-recordings" ]] || fail 'unexpected output location'
[[ ! -L "$target" && ! -L "$output" ]] || fail 'mount/output path may not be a symlink'
[[ -b "$device" ]] || fail "required disk UUID $uuid is absent"
actual_uuid=$(blkid -s UUID -o value "$device")
[[ "${actual_uuid^^}" == "${uuid^^}" ]] || fail 'device UUID mismatch'
[[ $(blkid -s TYPE -o value "$device") == ntfs ]] || fail 'expected an NTFS disk'

mkdir -p -- "$target"
[[ $(realpath -e -- "$target") == "$target" ]] || fail 'mount path resolves elsewhere'
if ! mountpoint -q -- "$target"; then
    # If NTFS refuses a clean writable mount, stop. Repair requires a separate
    # operator-approved operation, not an automatic launcher fallback.
    mount -t ntfs3 -o rw,nosuid,nodev,noexec,uid=1000,gid=1000,fmask=0077,dmask=0077 "$device" "$target"
fi
mountpoint -q -- "$target" || fail 'external disk is not mounted'
[[ $(findmnt -rn --mountpoint "$target" -o TARGET) == "$target" ]] || fail 'ambiguous or incorrect mountpoint'
[[ $(findmnt -rn --mountpoint "$target" -o FSTYPE) == ntfs3 ]] || fail 'mounted filesystem is not ntfs3'
# Validate against the block device directly: some container mount tables do
# not provide a UUID column even when blkid correctly identifies the disk.
source=$(findmnt -rn --mountpoint "$target" -o SOURCE)
[[ -b "$source" && "$source" -ef "$device" ]] || fail 'mounted device mismatch'
options=",$(findmnt -rn --mountpoint "$target" -o OPTIONS),"
[[ "$options" == *,rw,* && "$options" != *,ro,* ]] || fail 'filesystem is not writable'
[[ $(realpath -m -- "$output") == "$output" ]] || fail 'output resolves outside the external disk'
# No mkdir of output here: the unprivileged recorder's mount guard checks the
# pinned UUID again before creating data directories.
MOUNT_CHECK

docker exec -u 1000:1000 \
    -e "VLN_PROFILE=$profile" \
    -e VLN_ROBOT_ID=381 \
    -e "VLN_RECORD_OUTPUT=$output" \
    -e "VLN_RECORDING_MOUNT=$target" \
    -e "VLN_RECORDING_FS_UUID=$uuid" \
    "$container" /usr/bin/python3 /home/robot/flash/auto_pipeline/start_record_auto.py

printf 'Robot 381 recorder: http://127.0.0.1:8081 ; data: %s/381\n' "$output"
