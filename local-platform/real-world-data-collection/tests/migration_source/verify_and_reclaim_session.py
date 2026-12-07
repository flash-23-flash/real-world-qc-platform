"""Freshly verify a published CPFS copy before guarded robot-source reclamation.

Default: full CPFS reread followed by robot cleanup dry-run. --verify-only never
connects to the robot; --apply additionally authorizes the exact guarded cleanup.
Every invocation requires a new local audit path. No automatic cleanup retries.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import threading
import time
import uuid


RUNS = {"realworld_run_20260922_105214_8aa9e716", "rec_20260922_110742_1575c94d",
        "rec_20260922_114527_79abaee5"}
CPFS = "/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-22"
CONTAINER = "ex001_turing-localization-1"
WORKER_PID = 70374
WORKER_START_TICKS = 279833
WORKER_COMMAND = ["/home/robot/flash/.venv/bin/python", "/home/robot/flash/auto_pipeline/robot_return_worker.py",
                  "--output", "/home/robot/flash/recordings_auto", "--poll", "5"]
PRINT_LOCK = threading.Lock()


class DriverError(Exception):
    pass


def event(kind, **values):
    with PRINT_LOCK:
        print(json.dumps(dict(event=kind, epoch=time.time(), **values), sort_keys=True), flush=True)


def load_verifier():
    path = Path(__file__).with_name("verify_cpfs_session_copy.py")
    spec = importlib.util.spec_from_file_location("migration_cpfs_verifier", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_fresh_marker(marker, run_id):
    verifier = load_verifier()
    rows = verifier.validate_marker(marker, run_id, CPFS + "/" + run_id)
    age = time.time() - marker.get("current_reverified_epoch", 0)
    if (marker.get("current_reverified") is not True or not -300 <= age <= 300
            or marker.get("current_reverified_files") != len(rows)
            or marker.get("current_reverified_bytes") != sum(row["size"] for row in rows.values())):
        raise DriverError("fresh full CPFS reread evidence is missing or stale")


def stream_line(label, line, collected):
    line = line.rstrip("\r\n")
    collected.append(line)
    try:
        value = json.loads(line)
    except ValueError:
        value = None
    if isinstance(value, dict) and value.get("event") == "cpfs_reverified":
        marker = value.get("marker", {})
        event(label, detail=dict(event="cpfs_reverified", run_id=marker.get("run_id"),
                                files=marker.get("current_reverified_files"), bytes=marker.get("current_reverified_bytes")))
    else:
        event(label, detail=line)


def close_local_transport(process, threads):
    """Close only the SSH child owned by this local driver, never robot PIDs."""
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    for thread in threads:
        thread.join(timeout=2)
    if process is not None:
        def close_pipe(pipe):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
        closers = []
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                thread = threading.Thread(target=close_pipe, args=(pipe,), daemon=True)
                thread.start()
                closers.append(thread)
        for thread in closers:
            thread.join(timeout=2)


def run_cpfs(run_id, audit):
    code = Path(__file__).with_name("verify_cpfs_session_copy.py").read_text(encoding="utf-8")
    compile(code, "verify_cpfs_session_copy.py", "exec")
    remote = "python3 -c " + shlex.quote(code) + " --run-id " + shlex.quote(run_id)
    command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3", "new-dev-01", remote]
    record = audit["cpfs"] = dict(stdout=[], stderr=[], returncode=None,
                                 verifier_code_sha256=hashlib.sha256(code.encode()).hexdigest())
    process, threads = None, []
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        def drain(pipe, label, collected):
            for line in iter(pipe.readline, ""):
                stream_line(label, line, collected)
        for pipe, label, collected in ((process.stdout, "cpfs", record["stdout"]),
                                       (process.stderr, "cpfs_stderr", record["stderr"])):
            thread = threading.Thread(target=drain, args=(pipe, label, collected), daemon=True)
            threads.append(thread)
            thread.start()
        record["returncode"] = process.wait(timeout=1800)
        for thread in threads:
            thread.join(timeout=5)
        if any(thread.is_alive() for thread in threads):
            raise DriverError("CPFS verification output did not close cleanly")
        if record["returncode"] != 0:
            raise DriverError("canonical CPFS copy is not currently fully verified")
        markers = []
        for line in record["stdout"]:
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("event") == "cpfs_reverified":
                markers.append(value.get("marker"))
        if len(markers) != 1 or not isinstance(markers[0], dict):
            raise DriverError("CPFS verifier did not return exactly one trusted marker")
        validate_fresh_marker(markers[0], run_id)
        return markers[0]
    finally:
        close_local_transport(process, threads)


def validate_worker_snapshot(command, process_stat, expected_command, expected_ticks=279833):
    """Pure identity check; this same function is embedded in the robot guard."""
    args = [part.decode("utf-8", "strict") for part in command.split(b"\0") if part]
    tail = process_stat[process_stat.rfind(")") + 1:].split()
    if (process_stat.split(" ", 1)[0] != "70374" or len(tail) < 20 or args != expected_command
            or tail[0] != "T" or int(tail[19]) != expected_ticks):
        raise RuntimeError("owned paused worker command, state, or start time changed")
    return dict(pid=70374, state=tail[0], ppid=int(tail[1]), start_ticks=int(tail[19]))


def robot_code():
    cleanup = Path(__file__).with_name("reclaim_verified_source.py").read_text(encoding="utf-8")
    compile(cleanup, "reclaim_verified_source.py", "exec")
    code = "import json,sys\nfrom pathlib import Path\n" + inspect.getsource(validate_worker_snapshot)
    code += "\nnamespace={'__name__':'migration_cleanup_impl','__file__':'reclaim_verified_source.py'}\n"
    code += "exec(compile(" + repr(cleanup) + ",'reclaim_verified_source.py','exec'),namespace)\n"
    code += f"""
if '--apply' in sys.argv[1:]:
    try:
        process=Path('/proc/{WORKER_PID}')
        identity=validate_worker_snapshot((process/'cmdline').read_bytes(),(process/'stat').read_text(),{WORKER_COMMAND!r},{WORKER_START_TICKS})
        print(json.dumps(dict(event='paused_worker_identity_verified',**identity)),flush=True)
    except Exception as exc:
        print(json.dumps(dict(event='worker_identity_refused',error=str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__)),flush=True)
        raise SystemExit(2)
raise SystemExit(namespace['main']())
"""
    compile(code, "guarded_robot_cleanup", "exec")
    return code, hashlib.sha256(cleanup.encode()).hexdigest()


def channel_lines(pipe):
    """Paramiko may return str or bytes; either empty representation is EOF."""
    while True:
        line = pipe.readline()
        if not line:
            return
        yield line.decode("utf-8", "replace") if isinstance(line, bytes) else line


def run_robot(run_id, marker, apply, audit):
    # Credential lookup is deliberately after CPFS verification and only here.
    import paramiko
    password = os.environ["VLN_ROBOT_PASSWORD"]
    code, cleanup_sha = robot_code()
    command = ("docker exec -i " + shlex.quote(CONTAINER) + " python3 -c " + shlex.quote(code)
               + " --run-id " + shlex.quote(run_id) + " --paused-worker-pid " + str(WORKER_PID)
               + (" --apply" if apply else ""))
    record = audit["robot"] = dict(stdout=[], stderr=[], returncode=None, cleanup_code_sha256=cleanup_sha)
    client = paramiko.SSHClient()
    client.load_host_keys(str(Path.home() / ".ssh/known_hosts"))
    stderr_thread = None
    try:
        client.connect("PRIVATE_NETWORK_HOST", username="xr", password=password, look_for_keys=False,
                       allow_agent=False, timeout=10, auth_timeout=10)
        audit["source_cleanup_attempted"] = bool(apply)
        stdin, stdout, stderr = client.exec_command(command, timeout=300)
        def drain_stderr():
            for line in channel_lines(stderr):
                stream_line("robot_stderr", line, record["stderr"])
        stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
        stderr_thread.start()
        stdin.write(json.dumps(marker, sort_keys=True))
        stdin.flush()
        stdin.channel.shutdown_write()
        for line in channel_lines(stdout):
            stream_line("robot", line, record["stdout"])
        record["returncode"] = stdout.channel.recv_exit_status()
        stderr_thread.join(timeout=5)
        if stderr_thread.is_alive():
            raise DriverError("robot cleanup output did not close cleanly")
        if record["returncode"] != 0:
            raise DriverError("robot cleanup refused or stopped; do not retry automatically")
        wanted = "reclaim_complete" if apply else "reclaim_plan"
        results = []
        for line in record["stdout"]:
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("event") == wanted:
                results.append(value)
        if len(results) != 1 or results[0].get("run_id") != run_id:
            raise DriverError("robot did not confirm the requested cleanup outcome")
        audit["robot_result"] = results[0]
    finally:
        client.close()
        if stderr_thread is not None:
            stderr_thread.join(timeout=2)


def reserve_audit(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
        info = os.fstat(stream.fileno())
    return info.st_dev, info.st_ino


def finish_audit(path, value, owned_identity):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != owned_identity:
        raise DriverError("local audit file changed; refusing to overwrite it")
    temporary = path.with_name(path.name + ".tmp_" + uuid.uuid4().hex)
    with temporary.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    info = path.lstat()
    return info.st_dev, info.st_ino


def execute(args):
    if args.run_id not in RUNS or (args.apply and args.verify_only):
        raise DriverError("invalid run or mutually exclusive mode")
    mode = "apply" if args.apply else "verify_only" if args.verify_only else "dry_run"
    audit = dict(schema_version=1, run_id=args.run_id, destination=CPFS + "/" + args.run_id,
                 mode=mode, started_epoch=time.time(), cpfs_reverified=False, verification=None,
                 cpfs=None, robot=None, source_cleanup_attempted=False, automatic_retry_allowed=False,
                 status="starting")
    owned_identity = reserve_audit(args.audit, audit)
    result = 1
    try:
        marker = run_cpfs(args.run_id, audit)
        validate_fresh_marker(marker, args.run_id)
        audit.update(cpfs_reverified=True, verification=marker, status="cpfs_verified")
        owned_identity = finish_audit(args.audit, audit, owned_identity)
        if args.verify_only:
            audit["status"] = "verified_only"
        else:
            # Persist evidence and conservative intent before any remote apply.
            # A local interruption must never leave an apparently untouched audit.
            audit.update(status="applying" if args.apply else "checking_source",
                         source_cleanup_attempted=bool(args.apply))
            owned_identity = finish_audit(args.audit, audit, owned_identity)
            run_robot(args.run_id, marker, args.apply, audit)
            audit["status"] = "reclaim_complete" if args.apply else "dry_run_complete"
        result = 0
    except Exception as exc:
        audit["status"] = "failed"
        audit["error_type"] = type(exc).__name__
        audit["error"] = str(exc) if isinstance(exc, DriverError) else type(exc).__name__
        audit["source_cleanup_state"] = "partial_or_unknown" if audit["source_cleanup_attempted"] else "not_started"
    finally:
        audit["completed_epoch"] = time.time()
        finish_audit(args.audit, audit, owned_identity)
        event("driver_finished", run_id=args.run_id, mode=mode, status=audit["status"],
              cpfs_reverified=audit["cpfs_reverified"], source_cleanup_attempted=audit["source_cleanup_attempted"],
              audit=str(args.audit), automatic_retry_allowed=False)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, choices=sorted(RUNS))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--apply", action="store_true")
    modes.add_argument("--verify-only", action="store_true")
    parser.add_argument("--audit", required=True, type=Path)
    args = parser.parse_args()
    try:
        return execute(args)
    except Exception as exc:
        event("driver_refused", error_type=type(exc).__name__,
              error=str(exc) if isinstance(exc, DriverError) else type(exc).__name__, automatic_retry_allowed=False)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
