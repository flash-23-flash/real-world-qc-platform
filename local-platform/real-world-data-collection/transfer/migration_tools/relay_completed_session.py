"""Copy one closed robot session to CPFS; never delete or control ROS processes.

Robot credentials are read only from VLN_ROBOT_PASSWORD. Uses the existing
OpenSSH new-dev-01 profile for the receiving side. Source is independently
hashed while its tar stream is relayed, then CPFS is reread and verified.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import threading
import time
import uuid

import paramiko

RUNS = {"realworld_run_20260922_105214_8aa9e716", "rec_20260922_110742_1575c94d"}
SOURCE = "/home/robot/flash/recordings_auto/ex001_robot7/2026-09-22"
CPFS = "/opt/vln-data/USERS/flash/vln-recordings"
RECEIVER = "/opt/vln-data/USERS/flash/vln-pipeline/code/cpfs_stream_receiver.py"
CONTAINER = "ex001_turing-localization-1"


def event(kind, **fields):
    print(json.dumps({"event": kind, "epoch": time.time(), **fields}), flush=True)


def ssh_args(command):
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=20", "new-dev-01", command]


def dev_script(script):
    result = subprocess.run(ssh_args("python3 -"), input=script, text=True,
                            capture_output=True, check=True)
    return json.loads(result.stdout)


def robot_python(client, code):
    i, o, e = client.exec_command(f"docker exec -i {CONTAINER} nice -n 10 python3 -")
    i.write(code)
    i.flush()
    i.channel.shutdown_write()
    return o, e


def close_transfer(client, receiver, threads):
    """Bound cleanup to this relay's connections and local SSH child."""
    client.close()
    if receiver is not None and receiver.poll() is None:
        # A failed stream must not leave a receiver waiting forever for EOF.
        # Stop only our local SSH transport; no robot process is signalled.
        receiver.terminate()
        try:
            receiver.wait(timeout=5)
        except subprocess.TimeoutExpired:
            receiver.kill()
            receiver.wait(timeout=5)
    for thread in threads:
        if thread.ident is not None:
            thread.join(timeout=2)
    if receiver is not None:
        def close_pipe(pipe):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

        closers = []
        for pipe in (receiver.stdin, receiver.stdout, receiver.stderr):
            if pipe is not None:
                # An inherited pipe may still be held by an SSH proxy child.
                # Never wait indefinitely for a drain thread's buffer lock.
                closer = threading.Thread(target=close_pipe, args=(pipe,), daemon=True)
                closers.append(closer)
                closer.start()
        for closer in closers:
            closer.join(timeout=2)


def inventory_code(run):
    return f'''
import hashlib,json,os,time,urllib.request
from pathlib import Path
p=Path({SOURCE!r})/{run!r}
assert p.is_dir() and not p.is_symlink()
assert all(not a.is_symlink() for a in p.parents)
with urllib.request.urlopen('http://127.0.0.1:8081/api/status',timeout=5) as r:s=json.load(r)
assert s.get('session_dir')!=str(p),'refusing active session'
ep=json.loads((p/'episode.json').read_text())
assert ep.get('recording_status')=='completed' and (p/'LOCAL_READY').is_file()
assert ep.get('episode_id')==p.name and ep.get('robot_id')=='ex001_robot7'
rows=[]
for f in sorted(p.rglob('*')):
    assert not f.is_symlink(),'symlink in source'
    if f.is_dir():continue
    assert f.is_file(),'unsupported source entry'
    assert f.name not in ('MIGRATION_COPY.json','MIGRATION_VERIFIED.json')
    before=f.stat();h=hashlib.sha256()
    with f.open('rb') as stream:
        for chunk in iter(lambda:stream.read(4*1024*1024),b''):h.update(chunk)
    after=f.stat()
    assert (before.st_size,before.st_mtime_ns,before.st_ino)==(after.st_size,after.st_mtime_ns,after.st_ino),'source changed'
    rows.append(dict(path=f.relative_to(p).as_posix(),size=before.st_size,mtime_ns=before.st_mtime_ns,sha256=h.hexdigest(),inode=before.st_ino))
print(json.dumps(dict(run_id=p.name,source=str(p),files=rows,total_bytes=sum(x['size'] for x in rows))))
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", choices=sorted(RUNS), required=True)
    parser.add_argument("--max-mib-s", type=float, default=40)
    parser.add_argument("--audit", type=Path, required=True)
    args = parser.parse_args()
    stage = CPFS + "/.migration_incoming_" + args.run_id + "_" + uuid.uuid4().hex[:8]
    final = CPFS + "/raw/ex001_robot7/2026-09-22/" + args.run_id
    client = paramiko.SSHClient()
    client.load_host_keys(str(Path.home() / ".ssh/known_hosts"))
    client.connect("PRIVATE_NETWORK_HOST", username="xr", password=os.environ["VLN_ROBOT_PASSWORD"],
                   look_for_keys=False, allow_agent=False, timeout=10, auth_timeout=10)
    client.get_transport().default_window_size = 64 * 1024 * 1024
    target = dev_script(f'''
import json,os,shutil
from pathlib import Path
root=Path({CPFS!r});dest=Path({final!r})
assert root.is_dir() and not root.is_symlink()
assert not dest.exists(), 'final session already exists'
assert not Path({stage!r}).exists()
assert os.access(root,os.W_OK)
print(json.dumps(dict(free=shutil.disk_usage(root).free)))
''')
    if target["free"] < 60 * 1024**3:
        raise RuntimeError("CPFS has insufficient reported space")
    event("start", run_id=args.run_id, stage=stage, destination=final)
    hash_out, hash_err = robot_python(client, inventory_code(args.run_id))
    source_inventory = {}
    failures = []

    def hash_thread():
        try:
            data = hash_out.read()
            err = hash_err.read()
            code = hash_out.channel.recv_exit_status()
            if code:
                raise RuntimeError("source hashing failed: " + err.decode(errors="replace"))
            source_inventory.update(json.loads(data))
            event("source_hashed", files=len(source_inventory["files"]), bytes=source_inventory["total_bytes"])
        except Exception as exc:
            failures.append(str(exc))

    receiver = None
    all_threads = []
    try:
        hasher = threading.Thread(target=hash_thread, daemon=True)
        all_threads.append(hasher)
        hasher.start()
        command = "python3 " + shlex.quote(RECEIVER) + " --dest " + shlex.quote(stage) + " --run-id " + shlex.quote(args.run_id)
        receiver = subprocess.Popen(ssh_args(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        receiver_output = []

        def drain(pipe, label, collect=False):
            for line in iter(pipe.readline, b""):
                if collect:
                    receiver_output.append(line)
                event(label, detail=line.decode(errors="replace").strip())

        threads = [threading.Thread(target=drain, args=(receiver.stdout, "receiver", True), daemon=True),
                   threading.Thread(target=drain, args=(receiver.stderr, "receiver_progress"), daemon=True)]
        all_threads.extend(threads)
        for thread in threads:
            thread.start()
        tar_cmd = (f"docker exec {CONTAINER} nice -n 10 tar --format=posix -C " +
                   shlex.quote(SOURCE) + " -cf - -- " + shlex.quote(args.run_id))
        _, tar_out, tar_err = client.exec_command(tar_cmd)
        tar_errors = []

        def drain_tar():
            tar_errors.append(tar_err.read().decode(errors="replace"))

        tar_drain = threading.Thread(target=drain_tar, daemon=True)
        all_threads.append(tar_drain)
        tar_drain.start()
        total, start, last = 0, time.monotonic(), time.monotonic()
        while True:
            data = tar_out.read(1024 * 1024)
            if not data:
                break
            receiver.stdin.write(data)
            total += len(data)
            elapsed = time.monotonic() - start
            if args.max_mib_s > 0:
                delay = total / (args.max_mib_s * 1024**2) - elapsed
                if delay > 0:
                    time.sleep(min(delay, 1))
            if time.monotonic() - last >= 10:
                event("transfer", bytes=total, gib=round(total / 1024**3, 3),
                      mib_s=round(total / 1024**2 / elapsed, 2))
                last = time.monotonic()
            if failures:
                raise RuntimeError(failures[0])
        receiver.stdin.close()
        tar_rc = tar_out.channel.recv_exit_status()
        tar_drain.join()
        if tar_rc:
            raise RuntimeError(f"source tar failed {tar_rc}: {tar_errors}")
        receiver_rc = receiver.wait()
        for thread in threads:
            thread.join()
        if receiver_rc:
            raise RuntimeError(f"receiver failed {receiver_rc}")
        hasher.join()
        if failures:
            raise RuntimeError(failures[0])
        manifest = dev_script(f'''
import json
from pathlib import Path
print((Path({stage!r})/{args.run_id!r}/'MIGRATION_COPY.json').read_text())
''')
        source_rows = {row["path"]: row for row in source_inventory["files"]}
        target_rows = {row["path"]: row for row in manifest["files"]}
        if source_rows.keys() != target_rows.keys():
            raise RuntimeError("source/target file sets differ")
        for path, row in source_rows.items():
            for field in ("size", "sha256", "mtime_ns"):
                if row[field] != target_rows[path][field]:
                    raise RuntimeError(f"source/target mismatch {path}: {field}")
        event("source_manifest_matches", files=len(source_rows), bytes=source_inventory["total_bytes"])
        verify = subprocess.run(ssh_args(command + " --verify"), capture_output=True, text=True, check=True)
        event("disk_verified", detail=verify.stdout.strip())
        verification = {"kind": "robot_session_migration", "status": "verified", "run_id": args.run_id,
                        "source": source_inventory, "destination": final, "verified_epoch": time.time(),
                        "source_removed": False, "playback_ready": False}
        result = dev_script(f'''
import json,os,ctypes,errno
from pathlib import Path
stage=Path({stage!r})/{args.run_id!r};final=Path({final!r})
assert not final.exists()
final.parent.mkdir(parents=True,exist_ok=True)
assert all(not p.is_symlink() for p in final.parents)
data={verification!r}
with (stage/'MIGRATION_VERIFIED.json').open('x') as f:
    json.dump(data,f,indent=2);f.flush();os.fsync(f.fileno())
fd=os.open(stage,os.O_RDONLY|os.O_DIRECTORY)
try:os.fsync(fd)
finally:os.close(fd)
libc=ctypes.CDLL(None,use_errno=True)
renameat2=libc.renameat2
renameat2.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
renameat2.restype=ctypes.c_int
if renameat2(-100,os.fsencode(stage),-100,os.fsencode(final),1)!=0:
    error=ctypes.get_errno()
    raise OSError(error,os.strerror(error))
fd=os.open(final.parent,os.O_RDONLY|os.O_DIRECTORY)
try:os.fsync(fd)
finally:os.close(fd)
print(json.dumps(dict(final=str(final),verified=True)))
''')
        args.audit.parent.mkdir(parents=True, exist_ok=True)
        args.audit.write_text(json.dumps(verification, indent=2), encoding="utf-8")
        event("copy_complete_source_untouched", **result)
    finally:
        close_transfer(client, receiver, all_threads)


if __name__ == "__main__":
    main()
