"""Install the robot recorder on a systemd host, optionally in an existing ROS container.

No ROS packages, driver services, containers or recordings are replaced. Runtime
releases are real directories (the foreground runner deliberately rejects links).
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import uuid

from robot_deploy_bundle import (build_bundle, _credentials, _public_key,
                                 RECORDER_SCRIPTS, STATIC_FILES, TRANSFER_MODULES, SHARED_CONFIGS, return_policy)

UNIT = "vln-recorder.service"
MARKER = "# Managed by vln-robot-deploy-v1"
SCHEMA = "vln-robot-deploy-v1"
UNIT_PATH = Path("/etc/systemd/system") / UNIT
CTL_PATH = Path("/usr/local/bin/vln-recorderctl")


def command(argv, *, data=None, timeout=60, check=True):
    result = subprocess.run([str(x) for x in argv], input=data, text=True,
                            capture_output=True, timeout=timeout)
    if check and result.returncode:
        # Never dump arguments/input: credentials may be consumed by subprocesses.
        detail = (result.stderr or result.stdout).strip()[-2500:]
        raise RuntimeError(f"{Path(str(argv[0])).name} failed (exit {result.returncode}): {detail}")
    return result


def clean_path(value: str) -> Path:
    path = Path(value)
    if (not re.fullmatch(r"/[A-Za-z0-9_./-]+", value) or path == Path("/")
            or ".." in path.parts or value.startswith("//")):
        raise ValueError("paths must be absolute Linux paths without spaces, traversal or shell characters")
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError(f"symlinks are not allowed: {path}")
    return path


def overlapping(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def same_path_bind(mounts: list, target: Path) -> bool:
    """The longest covering mount wins; a nested read-only mount must not pass."""
    covering = [m for m in mounts if Path(m.get("Destination", "/missing")) == target
                or Path(m.get("Destination", "/missing")) in target.parents]
    if not covering:
        return False
    mount = max(covering, key=lambda m: len(Path(m["Destination"]).parts))
    return (mount.get("Type") == "bind" and mount.get("RW") is True
            and Path(mount.get("Source", "")) == Path(mount["Destination"]))


def source_digest(repo: Path, model: str) -> str:
    names = ["robot/recorder/run_recorder_foreground.py", "robot/recorder/robot_profile.py",
             "conversion/pipeline_common.py", "ops/robot_deploy.py",
             "ops/robot_deploy_bundle.py", "ops/robot_service_control.py"]
    names += ["transfer/" + n for n in TRANSFER_MODULES]
    names += ["robot/recorder/scripts/" + n for n in RECORDER_SCRIPTS]
    names += ["robot/recorder/static/" + n for n in STATIC_FILES]
    names += ["robot/recorder/config/" + n for n in
              (*SHARED_CONFIGS, "rec_ex002.conf" if model == "ex002" else "rec.conf")]
    digest = hashlib.sha256()
    for name in sorted(names):
        digest.update(name.encode() + b"\0" + (repo / name).read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def runtime_prefix(container: str, user: str) -> list[str]:
    return ["docker", "exec", "-i", container] if container else ["runuser", "-u", user, "--"]


def runtime_command(args, argv, **kwargs):
    return command(runtime_prefix(args.container, args.user) + list(argv), **kwargs)


def unit_text(release: Path, *, container: str, user: str, mount: str = "", fs_uuid: str = "") -> str:
    def quoted(argv):
        # systemd has its own quoting rules; JSON double quoting works for our
        # validated arguments. Percent specifiers must be escaped separately.
        return " ".join(json.dumps(str(x).replace("%", "%%")) for x in argv)
    prefix = ["/usr/bin/docker", "exec", container] if container else []
    helper = ["/usr/bin/python3", str(release / "robot_service_control.py")]
    environment = ""
    for key, val in (("VLN_RECORDING_MOUNT", mount), ("VLN_RECORDING_FS_UUID", fs_uuid)):
        if val:
            environment += "Environment=" + json.dumps(key + "=" + val) + "\n"
    # docker exec does not inherit the host unit environment unless explicitly passed.
    if container:
        prefix = ["/usr/bin/docker", "exec"]
        for key, val in (("VLN_RECORDING_MOUNT", mount), ("VLN_RECORDING_FS_UUID", fs_uuid)):
            if val:
                prefix += ["--env", key + "=" + val]
        prefix.append(container)
    return (MARKER + "\n[Unit]\nDescription=VLN robot recording service\n"
            + "After=network-online.target" + (" docker.service" if container else "") + "\n"
            + "Wants=network-online.target\nStartLimitIntervalSec=0\n"
            + "[Service]\nType=simple\n" + ("User=" + user + "\n" if not container else "")
            + "WorkingDirectory=" + str(release) + "\n" + environment
            + "ExecStart=" + quoted(prefix + helper + ["run", "--release", str(release)]) + "\n"
            + "ExecStop=" + quoted(prefix + helper + ["stop", "--release", str(release)]) + "\n"
            + "Restart=on-failure\nRestartSec=10\nKillMode=mixed\nTimeoutStopSec=180\n"
            + "UMask=0077\n[Install]\nWantedBy=multi-user.target\n")


def read_state(path: Path) -> dict | None:
    if not path.exists():
        return None
    clean_path(str(path))
    state = json.loads(path.read_text())
    if state.get("schema") != SCHEMA or state.get("unit") != UNIT:
        raise ValueError("existing deployment state is not owned by this installer")
    root = path.parent
    release = clean_path(state["release"])
    if release.parent != root / "releases" or not release.is_dir():
        raise ValueError("existing deployment release is invalid")
    return state


def assert_owned_file(path: Path):
    if path.exists() and MARKER not in path.read_text():
        raise ValueError(f"refusing to replace an unmanaged file: {path}")
    if path.is_symlink():
        raise ValueError(f"refusing symlink: {path}")


def atomic_write(path: Path, data: str, mode: int):
    temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    with temporary.open("x") as stream:
        stream.write(data)
    temporary.chmod(mode)
    os.replace(temporary, path)


def active() -> bool:
    return command(["systemctl", "is-active", "--quiet", UNIT], check=False).returncode == 0


def api_status(state: dict) -> dict:
    from robot_service_control import request_json
    return request_json(state)


def idle_guard(state: dict):
    from robot_service_control import require_idle
    require_idle(state)


def healthy(state: dict, *, timeout: float = 45) -> dict:
    deadline = time.monotonic() + timeout
    last = "service is not responding"
    while True:
        try:
            status = api_status(state)
            if status.get("phase") in {"error", "failed"}:
                raise RuntimeError("recorder reports an error; inspect the web page and service logs")
            disk = status.get("disk", {})
            if disk.get("probe_ok") is False or disk.get("blocked"):
                raise RuntimeError("recording storage is unavailable or below its free-space threshold")
            if state["config"]["return_enabled"]:
                worker = status.get("return_worker", {})
                if not worker.get("running") or worker.get("error"):
                    raise RuntimeError("return worker has not started; inspect service logs")
            return status
        except Exception as exc:
            last = str(exc)
        if time.monotonic() >= deadline:
            raise RuntimeError("recorder health check failed: " + last)
        time.sleep(1)


def port_free(host: str, port: int):
    with socket.socket() as sock:
        try:
            sock.bind((host, port))
        except OSError:
            raise RuntimeError(f"port {port} is already occupied; identify the existing service first") from None


def parser():
    p = argparse.ArgumentParser(description="Install the EX001/EX002 recording web service (does not start recording).")
    p.add_argument("--robot-id", required=True)
    p.add_argument("--model", required=True, choices=("ex001", "ex002"))
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--local-only", action="store_true")
    mode.add_argument("--credentials", type=Path)
    p.add_argument("--receipt-public-key", type=Path)
    p.add_argument("--output", default="/var/lib/vln-recorder/recordings")
    p.add_argument("--install-root", default="/opt/vln-recorder")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--storage", choices=("mcap", "sqlite3"), default="mcap")
    p.add_argument("--container", default="", help="Existing host-network ROS container with same-path writable binds")
    p.add_argument("--user", default=os.environ.get("SUDO_USER", "root"))
    p.add_argument("--ros-setup", default="")
    p.add_argument("--robot-setup", default="")
    p.add_argument("--ros-domain-id", type=int)
    p.add_argument("--rmw-implementation", default="")
    p.add_argument("--check-only", action="store_true")
    p.add_argument("--restart", action="store_true", help="Allow an idle existing service to update")
    return p


def preflight(args, repo: Path):
    if sys.platform != "linux" or sys.version_info < (3, 10):
        raise RuntimeError("run this installer on the robot's Linux systemd host with Python 3.10+")
    if os.geteuid() != 0:
        raise RuntimeError("run with sudo on the Linux host")
    if not Path("/run/systemd/system").is_dir():
        raise RuntimeError("systemd is required on the host; for ROS in Docker use --container from the host")
    for name in ("systemctl", "runuser", "bash", "python3"):
        if not shutil.which(name):
            raise RuntimeError(f"required host command is missing: {name}")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.robot_id):
        raise ValueError("invalid robot ID")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", args.user):
        raise ValueError("invalid service user")
    import pwd
    try:
        account = pwd.getpwnam(args.user)
    except KeyError:
        raise ValueError("service user does not exist on this host") from None
    root, output = clean_path(args.install_root), clean_path(args.output)
    if overlapping(root, output) or overlapping(root, repo) or overlapping(output, repo):
        raise ValueError("install root, recording output and repository must be separate directories")
    address = ipaddress.ip_address(args.host)
    if address.version != 4 or address.is_multicast or not 1 <= args.port <= 65535:
        raise ValueError("use a literal IPv4 host and port 1..65535")
    if args.ros_domain_id is not None and not 0 <= args.ros_domain_id <= 232:
        raise ValueError("ROS domain must be 0..232")
    if args.rmw_implementation and not re.fullmatch(r"rmw_[A-Za-z0-9_]+", args.rmw_implementation):
        raise ValueError("invalid RMW implementation")
    for path in (args.ros_setup, args.robot_setup):
        if path and path != "none":
            clean_path(path)
    if not args.local_only:
        if not args.receipt_public_key:
            raise ValueError("automatic return requires --receipt-public-key from the platform")
        _credentials(args.credentials)
        _public_key(args.receipt_public_key)
    elif args.receipt_public_key:
        raise ValueError("--receipt-public-key cannot be combined with --local-only")
    assert_owned_file(UNIT_PATH)
    assert_owned_file(CTL_PATH)
    state = read_state(root / "deployment_state.json")
    marker_path = root / ".installer.json"
    owned = False
    if marker_path.exists():
        clean_path(str(marker_path))
        marker = json.loads(marker_path.read_text())
        owned = marker == {"schema": SCHEMA, "root": str(root)}
        if not owned:
            raise ValueError("invalid installation ownership marker")
    if root.exists() and any(root.iterdir()) and state is None and not owned:
        raise ValueError("install root is nonempty and not managed by this installer; choose a new path")
    if UNIT_PATH.exists() and state is None:
        raise ValueError("another managed installation already owns vln-recorder.service")
    if state and UNIT_PATH.exists() and state["release"] not in UNIT_PATH.read_text():
        raise ValueError("the systemd unit belongs to a different deployment release")
    if CTL_PATH.exists() and str(root / "deployment_state.json") not in CTL_PATH.read_text():
        raise ValueError("the control command belongs to a different installation")
    if state and state["robot_id"] != args.robot_id:
        raise ValueError("robot ID differs from existing deployment; do not relabel this robot's recordings")
    if args.container:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.container) or not shutil.which("docker"):
            raise ValueError("invalid container name or missing Docker")
        info = json.loads(command(["docker", "inspect", args.container]).stdout)[0]
        if not info["State"]["Running"] or info["HostConfig"]["NetworkMode"] != "host":
            raise ValueError("ROS container must be running and use host networking")
        for target in (root, output):
            if not same_path_bind(info.get("Mounts", []), target):
                raise ValueError(f"container needs an existing writable same-path bind mount covering {target}")
    mount, fs_uuid = os.environ.get("VLN_RECORDING_MOUNT", ""), os.environ.get("VLN_RECORDING_FS_UUID", "")
    if bool(fs_uuid) != bool(mount):
        raise ValueError("VLN_RECORDING_MOUNT and VLN_RECORDING_FS_UUID must be configured together")
    if fs_uuid and not re.fullmatch(r"[A-Za-z0-9-]+", fs_uuid):
        raise ValueError("invalid recording filesystem UUID")
    if mount:
        required_mount = clean_path(mount)
        if not required_mount.is_mount() or not (output == required_mount or required_mount in output.parents):
            raise ValueError("required recording disk is not mounted or output is outside it")
        if fs_uuid and command(["findmnt", "-n", "-o", "UUID", "--target", mount]).stdout.strip() != fs_uuid:
            raise ValueError("recording filesystem UUID does not match")
    nearest = output
    while not nearest.exists():
        nearest = nearest.parent
    if not nearest.is_dir() or shutil.disk_usage(nearest).free < 25_000_000_000:
        raise ValueError("recording output needs a writable disk with at least 25 GB free")
    probe_env = ["PYTHONDONTWRITEBYTECODE=1"]
    for key, value in (("VLN_ROS_SETUP", args.ros_setup), ("VLN_ROBOT_SETUP", args.robot_setup),
                       ("ROS_DOMAIN_ID", args.ros_domain_id), ("RMW_IMPLEMENTATION", args.rmw_implementation)):
        if value is not None and value != "":
            probe_env.append(f"{key}={value}")
    # Run precisely the launcher's ROS-selection code in the target environment;
    # no temp files or service mutations, including in --check-only mode.
    source = (repo / "robot/recorder/scripts/run_web.sh").read_text()
    result = runtime_command(args, ["env", *probe_env, "bash", "-s", "--", "--check-runtime", args.storage],
                             data=source, timeout=60)
    try:
        probe = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError("ROS runtime probe did not return valid JSON") from None
    args.ros_setup = probe["ros_setup"]
    args.robot_setup = probe["robot_setup"]
    if args.ros_domain_id is None and probe.get("ros_domain_id") not in (None, ""):
        args.ros_domain_id = int(probe["ros_domain_id"])
    if not args.rmw_implementation:
        args.rmw_implementation = probe.get("rmw_implementation", "")
    if not args.ros_setup:
        raise RuntimeError("no persistent ROS setup resolved; specify --ros-setup for systemd startup")
    if not probe.get("yaml_available") or not args.local_only:
        runtime_command(args, ["/usr/bin/python3", "-c", "import venv, ensurepip"], timeout=30)
    runtime_command(args, ["/usr/bin/python3", "-c",
        "import os,signal; fd=os.pidfd_open(os.getpid()); signal.pidfd_send_signal(fd,0); os.close(fd)"], timeout=30)
    uid, gid = (int(probe["uid"]), int(probe["gid"])) if args.container else (account.pw_uid, account.pw_gid)
    if output.exists():
        runtime_command(args, ["/usr/bin/python3", "-c",
            "import os,sys; sys.exit(0 if os.path.isdir(sys.argv[1]) and os.access(sys.argv[1], os.W_OK|os.X_OK) else 1)",
            str(output)])
    config = {key: getattr(args, key) for key in
              ("robot_id", "model", "host", "port", "storage", "container", "user",
               "ros_setup", "robot_setup", "ros_domain_id", "rmw_implementation")}
    config.update(output_root=str(output), return_enabled=not args.local_only,
                  recording_mount=mount, recording_fs_uuid=fs_uuid)
    if active():
        if not state:
            raise RuntimeError("existing recorder service is not managed by this installation")
        api_status(state)  # Fail closed if identity or availability cannot be checked.
        if state["host"] != args.host or state["port"] != args.port:
            port_free(args.host, args.port)
    else:
        port_free(args.host, args.port)
    return root, output, state, config, probe, uid, gid


def secrets_match(args, state: dict) -> bool:
    if args.local_only:
        return True
    release = Path(state["release"])
    return (_credentials(args.credentials) == _credentials(release / "credentials.json")
            and _public_key(args.receipt_public_key) == _public_key(release / "keys/cpfs_receipt_ed25519.pub.pem"))


def install(args, repo: Path):
    root, output, previous, config, probe, uid, gid = preflight(args, repo)
    previous_policy = None
    if previous:
        policy_path = Path(previous["release"]) / "return_policy.json"
        if policy_path.exists() or policy_path.is_symlink():
            clean_path(str(policy_path))
            previous_policy = return_policy(str(output), json.loads(policy_path.read_text(encoding="utf-8")))
    digest = source_digest(repo, args.model)
    unchanged = (previous and previous["config"] == config
                 and previous["source_digest"] == digest and secrets_match(args, previous))
    if previous and not unchanged and not args.restart:
        raise RuntimeError("code/configuration changed; finish the recording and redeploy with --restart")
    if previous and (args.restart or not active()):
        if active():
            idle_guard(previous)
    if args.check_only:
        print("Preflight passed. No files, dependencies or services changed.")
        if not probe.get("yaml_available"):
            print("Deployment will install PyYAML in the private runtime dependency directory.")
        return
    if unchanged and not args.restart:
        if not active():
            command(["systemctl", "start", UNIT])
        healthy(previous)
        print(f"Existing recorder is healthy; no deployment needed. http://<robot-ip>:{args.port}/")
        return
    root.mkdir(parents=True, exist_ok=True, mode=0o755)
    atomic_write(root / ".installer.json", json.dumps({"schema": SCHEMA, "root": str(root)}) + "\n", 0o644)
    releases = root / "releases"
    clean_path(str(releases))
    releases.mkdir(exist_ok=True, mode=0o755)
    if not output.exists():
        output.mkdir(parents=True, mode=0o755)
        os.chown(output, uid, gid)  # Never recursively chown existing recordings.
    release = releases / (time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8])
    worker = str(release / ".venv/bin/python") if not args.local_only else "/usr/bin/python3"
    build_bundle(repo, release, runtime_root=str(release), output=str(output),
                 robot_id=args.robot_id, model=args.model, host=args.host, port=args.port,
                 storage=args.storage, return_enabled=not args.local_only, worker_python=worker,
                 credentials=args.credentials, receipt_key=args.receipt_public_key,
                 ros_setup=args.ros_setup, robot_setup=args.robot_setup,
                 ros_domain_id=args.ros_domain_id, rmw_implementation=args.rmw_implementation,
                 existing_return_policy=previous_policy)
    shutil.copyfile(repo / "ops/robot_service_control.py", release / "robot_service_control.py")
    for directory, dirs, files in os.walk(release):
        os.chown(directory, uid, gid)
        for name in files:
            os.chown(Path(directory) / name, uid, gid)
    if not probe.get("yaml_available") or not args.local_only:
        runtime_command(args, ["/usr/bin/python3", "-m", "venv", str(release / ".venv")], timeout=120)
        pip = [str(release / ".venv/bin/python"), "-m", "pip", "install", "--disable-pip-version-check"]
        if not probe.get("yaml_available"):
            runtime_command(args, pip + ["--target", str(release / "webdeps"), "PyYAML>=6,<7"], timeout=300)
        if not args.local_only:
            runtime_command(args, pip + ["minio>=7.2,<8", "cryptography>=42,<45"], timeout=300)
            runtime_command(args, [worker, "-c", "import minio,cryptography"], timeout=30)
    # Validate paths/profile/credentials as the real service user before replacing
    # the old unit. The foreground dry run never executes the recorder.
    runtime_command(args, ["env", "-i", "PATH=/usr/bin:/bin", "/usr/bin/python3", "-c",
        "import sys; sys.path.insert(0,sys.argv[1]); from run_recorder_foreground import prepare_launch; "
        "prepare_launch(sys.argv[1]+'/robot_profile.json'); print('Recorder profile validated')", str(release)], timeout=30)
    new_unit = unit_text(release, container=args.container, user=args.user,
                         mount=config["recording_mount"], fs_uuid=config["recording_fs_uuid"])
    unit_candidate = release / UNIT
    unit_candidate.write_text(new_unit)
    if shutil.which("systemd-analyze"):
        command(["systemd-analyze", "verify", str(unit_candidate)], timeout=30)
    new_state = dict(schema=SCHEMA, unit=UNIT, release=str(release), robot_id=args.robot_id,
                     output_root=str(output), host=args.host, port=args.port,
                     config=config, source_digest=digest)
    state_path, control = root / "deployment_state.json", root / "robot_service_control.py"
    old_unit = UNIT_PATH.read_text() if UNIT_PATH.exists() else None
    old_ctl = CTL_PATH.read_text() if CTL_PATH.exists() else None
    old_control = control.read_text() if control.exists() else None
    was_active = active()
    was_enabled = command(["systemctl", "is-enabled", "--quiet", UNIT], check=False).returncode == 0
    if was_active:
        idle_guard(previous)  # Recheck after downloads, immediately before stopping.
        command(["systemctl", "stop", UNIT], timeout=190)
    try:
        atomic_write(UNIT_PATH, new_unit, 0o644)
        atomic_write(control, (repo / "ops/robot_service_control.py").read_text(), 0o644)
        atomic_write(state_path, json.dumps(new_state, indent=2) + "\n", 0o644)
        wrapper = ("#!/usr/bin/env bash\n" + MARKER + "\nset -euo pipefail\nexec /usr/bin/python3 "
                   + shlex.quote(str(control)) + " ctl --state " + shlex.quote(str(state_path)) + ' "$@"\n')
        atomic_write(CTL_PATH, wrapper, 0o755)
        command(["systemctl", "daemon-reload"])
        command(["systemctl", "enable", "--now", UNIT], timeout=60)
        healthy(new_state)
    except Exception:
        # An operator might have opened the new UI during deployment. Never
        # roll back by terminating a new recording that has already begun.
        if active():
            try:
                idle_guard(new_state)
            except Exception:
                raise RuntimeError("new service needs attention; cannot confirm it is idle, so it was left running. Inspect vln-recorderctl status/logs") from None
            command(["systemctl", "stop", UNIT], timeout=190)
        for target, content, mode in ((UNIT_PATH, old_unit, 0o644), (CTL_PATH, old_ctl, 0o755),
                                       (control, old_control, 0o644),
                                       (state_path, json.dumps(previous, indent=2) if previous else None, 0o644)):
            if content is None:
                target.unlink(missing_ok=True)  # Only files created by this transaction.
            else:
                atomic_write(target, content, mode)
        if not was_enabled:
            command(["systemctl", "disable", UNIT], check=False)
        command(["systemctl", "daemon-reload"])
        if was_active:
            command(["systemctl", "start", UNIT], timeout=60)
        raise
    print(f"Recorder installed and enabled at boot. http://<robot-ip>:{args.port}/")
    print(f"Recordings: {output}\nControl: sudo vln-recorderctl status|verify|logs|start|stop|restart")
    print("No recording has been started. Check topics in the UI before recording a short acceptance sample.")


def main():
    args = parser().parse_args()
    repo = Path(__file__).resolve().parents[1]
    try:
        if args.check_only or sys.platform != "linux" or os.geteuid() != 0:
            install(args, repo)
        else:
            import fcntl
            # Only deployment mutates this lock; --check-only stays read-only.
            with open("/run/lock/vln-robot-deploy.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                install(args, repo)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print("Deployment stopped: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
