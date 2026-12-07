#!/usr/bin/env bash
# Host launcher for the explicitly approved local-disk fallback on robot 90.
# Starts the web service only; never starts a recording or restarts ROS.
set -euo pipefail
[[ $# == 0 || ( $# == 1 && "$1" == --mount-only ) ]] || exit 2
exec 9>/home/robot/flash/.record-local-mount.lock
flock -w 15 9
python3 - <<'PY'
import json, os, pathlib, subprocess
source = pathlib.Path('/home/robot/flash/recordings_local')
for path in [source, *source.parents]:
    if path.is_symlink():
        raise RuntimeError('Local recording source must not contain symlinks')
if not source.is_dir():
    raise RuntimeError('Local recording directory missing: ' + str(source))
if subprocess.check_output(['hostname'], text=True).strip() != 'xr-msi-ex001-90':
    raise RuntimeError('This launcher is pinned to robot 90')
info = source.stat()
request = {'device': info.st_dev, 'inode': info.st_ino}
code = r'''
import ctypes, json, os, pathlib, subprocess, sys
expected=json.loads(sys.argv[1])
source=pathlib.Path('/host/proc/1/root/home/robot/flash/recordings_local')
target=pathlib.Path('/mnt/vln-local')
identity=lambda p: {'device':p.stat().st_dev,'inode':p.stat().st_ino}
if identity(source)!=expected: raise RuntimeError('Host source identity does not match container view')
if target.is_symlink(): raise RuntimeError('Refusing symlink mountpoint')
mounted=subprocess.run(['mountpoint','-q',str(target)]).returncode==0
if not mounted:
    if target.exists() and any(target.iterdir()):
        raise RuntimeError('Refusing to hide existing files at local mountpoint')
    target.mkdir(exist_ok=True)
    # Clone in the host mount namespace, then attach in this container.
    # Traditional mount --bind cannot clone a foreign /proc/PID/root mount.
    libc=ctypes.CDLL(None,use_errno=True)
    libc.setns.argtypes=[ctypes.c_int,ctypes.c_int]
    libc.open_tree.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
    libc.move_mount.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
    def checked(value,operation):
        if value<0:
            error=ctypes.get_errno()
            raise OSError(error,operation+': '+os.strerror(error))
        return value
    original_ns=os.open('/proc/self/ns/mnt',os.O_RDONLY|os.O_CLOEXEC)
    host_ns=os.open('/host/proc/1/ns/mnt',os.O_RDONLY|os.O_CLOEXEC)
    source_fd=os.open(str(source),os.O_PATH|os.O_DIRECTORY|os.O_CLOEXEC)
    target_fd=os.open(str(target),os.O_PATH|os.O_DIRECTORY|os.O_CLOEXEC)
    tree_fd=None
    try:
        checked(libc.setns(host_ns,0x00020000),'enter host mount namespace')
        try:
            tree_fd=checked(libc.open_tree(source_fd,b'',1|os.O_CLOEXEC|0x1000),'clone local recording directory')
        finally:
            checked(libc.setns(original_ns,0x00020000),'restore container mount namespace')
        checked(libc.move_mount(tree_fd,b'',target_fd,b'',0x4|0x40),'attach local recording directory')
    finally:
        for fd in [tree_fd,target_fd,source_fd,host_ns,original_ns]:
            if fd is not None: os.close(fd)
if identity(target)!=expected: raise RuntimeError('Existing local mount has another source')
if not (target/'vln-recordings').is_dir(): raise RuntimeError('Recording output directory missing')
print('LOCAL_BIND_OK /mnt/vln-local -> /home/robot/flash/recordings_local')
'''
subprocess.run(['docker','exec','-i','-u','0','ex001_turing-localization-1',
                'python3','-',json.dumps(request)],input=code,text=True,check=True)
PY
if [[ "${1:-}" == --mount-only ]]; then exit 0; fi
docker exec ex001_turing-localization-1 /usr/bin/python3 /home/robot/flash/auto_pipeline/start_record_auto.py
echo 'Recorder: http://127.0.0.1:8081/ ; local data: /home/robot/flash/recordings_local/vln-recordings'
