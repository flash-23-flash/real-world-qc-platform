"""Build the recorder's standalone runtime without installing or starting it.

The archive uses module directories; the recorder runtime predates that layout.
Copy an explicit allowlist into its expected layout, never private machine files.
The destination is a new or empty directory, and source files are never changed.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import tempfile
from typing import Any
from urllib.parse import urlsplit


MINIO_KEYS = frozenset({"MINIO_ENDPOINT", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY",
                        "MINIO_BUCKET", "MINIO_PREFIX", "MINIO_REGION", "MINIO_SECURE"})
TRANSFER_MODULES = ("robot_return_worker.py", "cpfs_receipt.py", "robot_archive_safety.py",
                    "robot_verified_cleanup.py", "sync_cpfs_session.py", "robot_return_policy.py")
RECORDER_SCRIPTS = ("run_web.sh", "web_recorder.py", "recorder_runtime.py",
                    "recorder_storage.py", "recorder_topics.py", "camera_decimator.py",
                    "collection_tasks.py", "control_events.py")
SHARED_CONFIGS = ("navigation_task.json", "camera_downsample.json")
STATIC_FILES = ("index.html", "recorder.css", "recorder.js", "topic_selection.css")
_ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")


def _linux_path(value: str, label: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or any(ord(c) < 32 for c in value):
        raise ValueError(f"{label} must be an absolute Linux path")
    path = PurePosixPath(value)
    if not path.is_absolute() or value.startswith("//") or ".." in path.parts or path == PurePosixPath("/"):
        raise ValueError(f"{label} must be an absolute Linux path without parent traversal")
    return path


def _regular_file(path: Path, label: str, limit: int | None = None) -> bytes:
    try:
        if any(item.is_symlink() for item in (path, *path.parents)) or not path.is_file():
            raise ValueError
        if limit is not None and path.stat().st_size > limit:
            raise ValueError
        return path.read_bytes()
    except (OSError, ValueError):
        raise ValueError(f"{label} must be a readable regular file without symlinks") from None


def _placeholder(value: str) -> bool:
    normalized = value.strip().lower()
    return (not normalized or any(c in normalized for c in "<>\r\n\x00")
            or normalized in {"changeme", "change-me", "replace-me", "todo", "your-access-key",
                              "your-secret-key", "access-key", "secret-key", "bucket", "endpoint"}
            or "private_network_host" in normalized or "example.invalid" in normalized)


def _credentials(path: Path) -> dict[str, str]:
    raw = _regular_file(path, "credentials", 128 * 1024)
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise ValueError("credentials permissions must be 0600")
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) - MINIO_KEYS:
            raise ValueError
        if any(not isinstance(item, str) for key, item in value.items() if key != "MINIO_SECURE"):
            raise ValueError
        if any(_placeholder(value.get(key, "")) for key in
               ("MINIO_ENDPOINT", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY", "MINIO_BUCKET")):
            raise ValueError
        endpoint = urlsplit("//" + value["MINIO_ENDPOINT"])
        if (not endpoint.hostname or endpoint.username or endpoint.password or endpoint.path
                or endpoint.query or endpoint.fragment or " " in value["MINIO_ENDPOINT"]):
            raise ValueError
        if endpoint.port is not None and not 1 <= endpoint.port <= 65535:
            raise ValueError
        bucket = value["MINIO_BUCKET"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket) or ".." in bucket:
            raise ValueError
        prefix = value.get("MINIO_PREFIX", "vln-recordings")
        if (not prefix or "\\" in prefix or ":" in prefix or any(ord(c) < 32 for c in prefix)
                or any(part in {"", ".", ".."} for part in prefix.split("/"))):
            raise ValueError
        secure = value.get("MINIO_SECURE", "0")
        if not isinstance(secure, (str, bool)):
            raise ValueError
        if isinstance(secure, str) and secure.lower() not in {"0", "1", "false", "true"}:
            raise ValueError
        value["MINIO_SECURE"] = "1" if secure is True or str(secure).lower() in {"1", "true"} else "0"
        value.setdefault("MINIO_PREFIX", "vln-recordings")
        value.setdefault("MINIO_REGION", "us-east-1")
        if not value["MINIO_REGION"] or any(ord(c) < 32 for c in value["MINIO_REGION"]):
            raise ValueError
        return value
    except (ValueError, TypeError, UnicodeError, AttributeError):
        # Do not include malformed JSON, field values or SDK/URL exceptions.
        raise ValueError("credentials must contain valid MINIO fields and non-placeholder endpoint, access key, secret key and bucket") from None


def _public_key(path: Path) -> bytes:
    raw = _regular_file(path, "CPFS public key", 16384)
    try:
        match = re.fullmatch(rb"\s*-----BEGIN PUBLIC KEY-----\s+([A-Za-z0-9+/=\r\n]+)\s+-----END PUBLIC KEY-----\s*", raw)
        if match is None:
            raise ValueError
        der = base64.b64decode(re.sub(rb"\s+", b"", match[1]), validate=True)
        if len(der) != len(_ED25519_SPKI_PREFIX) + 32 or not der.startswith(_ED25519_SPKI_PREFIX):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("CPFS public key must be an existing Ed25519 PUBLIC KEY PEM; private or other key types are rejected") from None
    return b"-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(der) + b"\n-----END PUBLIC KEY-----\n"


def return_policy(output: str, existing: dict | None = None) -> dict:
    """Create a local DAgger hold or preserve its original cutoff on upgrade."""
    if existing is None:
        return {"schema_version": "vln-return-policy-1", "dagger_mode": "local_only",
                "output_root": output, "effective_at": datetime.now(timezone.utc).isoformat(),
                "existing_dagger_sessions": [], "manual_release_sessions": []}
    if (not isinstance(existing, dict) or existing.get("schema_version") != "vln-return-policy-1"
            or existing.get("dagger_mode") != "local_only" or existing.get("output_root") != output):
        raise ValueError("existing DAgger return policy has invalid identity or a different output root")
    try:
        timestamp = datetime.fromisoformat(existing["effective_at"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            raise ValueError
        for key in ("existing_dagger_sessions", "manual_release_sessions"):
            values = existing.get(key, [])
            if not isinstance(values, list):
                raise ValueError
            for value in values:
                if (not isinstance(value, str) or not value or "\\" in value
                        or value.startswith("/") or any(part in {"", ".", ".."} for part in value.split("/"))):
                    raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("existing DAgger return policy has invalid activation time or session paths") from None
    return dict(existing)


def _launch(root: str, ros_setup: str, robot_setup: str,
            ros_domain_id: int | None, rmw_implementation: str) -> str:
    # Profile values must not be overridden by another installation's shell env.
    # Keep recording mount/UUID guards: those are deliberately set by the host.
    clear = ("VLN_PROFILE VLN_PIPELINE_ROOT VLN_PIPELINE_PYTHON VLN_RECORD_OUTPUT VLN_ROBOT_ID "
             "VLN_RECORD_HOST VLN_RECORD_PORT VLN_RECORDER_CONFIG VLN_RECORDER_TASK "
             "VLN_RECORD_STORAGE VLN_RECORD_ALL_TOPICS VLN_RECORDER_PYTHONPATH "
             "VLN_DISK_RESERVE_GB VLN_DISK_STOP_FREE_GB VLN_DISK_RESUME_FREE_GB "
             "VLN_DISK_MAX_BACKLOG_GB VLN_DISK_MAX_SESSION_GB VLN_DISK_ONLY "
             "VLN_CPFS_RECEIPT_PUBLIC_KEY VLN_CREDENTIALS_FILE VLN_ROS_CONTAINER VLN_DERIVE_PYTHON")
    lines = ["#!/usr/bin/env bash", "set -euo pipefail", "unset " + clear,
             "unset " + " ".join(sorted(MINIO_KEYS)),
             "export VLN_ROS_SETUP=" + shlex.quote(ros_setup),
             "export VLN_ROBOT_SETUP=" + shlex.quote(robot_setup)]
    if ros_domain_id is not None:
        lines.append("export ROS_DOMAIN_ID=" + str(ros_domain_id))
    if rmw_implementation:
        lines.append("export RMW_IMPLEMENTATION=" + shlex.quote(rmw_implementation))
    lines.extend(["bundle_webdeps=" + shlex.quote(root + "/webdeps"),
                  'if [[ -d "$bundle_webdeps" ]]; then',
                  '  export PYTHONPATH="$bundle_webdeps${PYTHONPATH:+:$PYTHONPATH}"',
                  "fi"])
    lines.extend(["export PYTHONUNBUFFERED=1 PYTHONUTF8=1",
                  "exec /usr/bin/python3 " + shlex.quote(root + "/run_recorder_foreground.py")
                  + " --profile " + shlex.quote(root + "/robot_profile.json"), ""])
    return "\n".join(lines)


def build_bundle(repo: Path, destination: Path, *, runtime_root: str, output: str,
                 robot_id: str, model: str, host: str = "0.0.0.0", port: int = 8081,
                 storage: str = "mcap", return_enabled: bool = False,
                 worker_python: str = "/usr/bin/python3", credentials: Path | None = None,
                 receipt_key: Path | None = None, ros_setup: str = "", robot_setup: str = "",
                 ros_domain_id: int | None = None, rmw_implementation: str = "",
                 existing_return_policy: dict | None = None) -> dict[str, Any]:
    """Create a standalone bundle; ``runtime_root`` is its eventual Linux path.

    No package installation, ROS command, network request or service action runs.
    The machine profile and deployment manifest contain no MinIO secrets.
    """
    root_path, output_path = _linux_path(runtime_root, "runtime root"), _linux_path(output, "recording output")
    policy = return_policy(output_path.as_posix(), existing_return_policy)
    _linux_path(worker_python, "worker Python")
    if root_path == output_path or root_path in output_path.parents or output_path in root_path.parents:
        raise ValueError("runtime root and recording output must not overlap")
    if not isinstance(robot_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", robot_id):
        raise ValueError("robot ID must contain letters, digits, underscores or hyphens")
    model = model.lower() if isinstance(model, str) else ""
    if model not in {"ex001", "ex002"}:
        raise ValueError("model must be ex001 or ex002")
    try:
        address = ipaddress.ip_address(host)
        if address.version != 4 or address.is_multicast:
            raise ValueError
    except ValueError:
        raise ValueError("host must be a literal unicast IPv4 address or 0.0.0.0") from None
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be an integer between 1 and 65535")
    if storage not in {"mcap", "sqlite3"} or not isinstance(return_enabled, bool):
        raise ValueError("unsupported storage or return mode")
    for value, label in ((ros_setup, "ROS setup"), (robot_setup, "robot setup")):
        if value and not (label == "robot setup" and value == "none"):
            _linux_path(value, label)
    if ros_domain_id is not None and (isinstance(ros_domain_id, bool) or not isinstance(ros_domain_id, int)
                                      or not 0 <= ros_domain_id <= 232):
        raise ValueError("ROS domain ID must be an integer from 0 to 232")
    if not isinstance(rmw_implementation, str) or (rmw_implementation and not re.fullmatch(r"rmw_[A-Za-z0-9_]+", rmw_implementation)):
        raise ValueError("invalid RMW implementation")
    secret_values = key_bytes = None
    if return_enabled:
        if credentials is None or receipt_key is None:
            raise ValueError("automatic return requires private credentials and the platform's existing public key")
        secret_values, key_bytes = _credentials(Path(credentials)), _public_key(Path(receipt_key))
    elif credentials is not None or receipt_key is not None:
        raise ValueError("credentials and a receipt key require automatic return to be enabled")

    repo, destination = Path(repo).absolute(), Path(destination).absolute()
    if any(item.is_symlink() for item in (destination, *destination.parents)):
        raise ValueError("bundle destination must not contain symlinks")
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise ValueError("bundle destination must be new or empty")
    config = "rec_ex002.conf" if model == "ex002" else "rec.conf"
    sources = {name: repo / "robot/recorder" / name
               for name in ("run_recorder_foreground.py", "robot_profile.py")}
    sources.update({name: repo / "transfer" / name for name in TRANSFER_MODULES})
    sources["pipeline_common.py"] = repo / "conversion/pipeline_common.py"
    for name in RECORDER_SCRIPTS:
        sources["recorder_integrated/scripts/" + name] = repo / "robot/recorder/scripts" / name
    for name in STATIC_FILES:
        sources["recorder_integrated/static/" + name] = repo / "robot/recorder/static" / name
    for name in (config, *SHARED_CONFIGS):
        sources["recorder_integrated/config/" + name] = repo / "robot/recorder/config" / name
    # Resolve and read the complete allowlist before creating any destination.
    contents = {relative: _regular_file(source, "required bundle source") for relative, source in sources.items()}
    # A Windows checkout may convert shell scripts to CRLF; Linux needs LF.
    contents = {name: value.replace(b"\r\n", b"\n") if name.endswith(".sh") else value
                for name, value in contents.items()}
    root = root_path.as_posix()
    profile = {"robot_id": robot_id, "pipeline_root": root, "output_root": output_path.as_posix(),
               "pipeline_python": worker_python, "derive_python": "/usr/bin/python3",
               "recorder": {"host": host, "port": port, "config": "recorder_integrated/config/" + config,
                            "task": "recorder_integrated/config/navigation_task.json", "storage": storage,
                            "all_topics": False, "return_worker": return_enabled},
               "storage_policy": {"reserve_gb": 20, "stop_free_gb": 22, "resume_free_gb": 25,
                                  "max_backlog_gb": 50, "max_session_gb": 0, "disk_only": not return_enabled}}
    if return_enabled:
        profile["receipt_public_key"] = root + "/keys/cpfs_receipt_ed25519.pub.pem"
    contents["robot_profile.json"] = (json.dumps(profile, ensure_ascii=False, indent=2) + "\n").encode()
    contents["return_policy.json"] = (json.dumps(policy, ensure_ascii=False, indent=2) + "\n").encode()
    contents["launch.sh"] = _launch(root, ros_setup, robot_setup, ros_domain_id, rmw_implementation).encode()
    manifest = {"schema_version": "vln-robot-deployment-1", "robot_id": robot_id, "model": model,
                "runtime_root": root, "output_root": output_path.as_posix(), "host": host, "port": port,
                "storage": storage, "return_enabled": return_enabled,
                "ros_setup": ros_setup, "robot_setup": robot_setup, "ros_domain_id": ros_domain_id,
                "rmw_implementation": rmw_implementation,
                "files": {name: hashlib.sha256(value).hexdigest() for name, value in sorted(contents.items())}}
    contents["deployment_manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    if return_enabled:
        contents["credentials.json"] = (json.dumps(secret_values, indent=2) + "\n").encode()
        contents["keys/cpfs_receipt_ed25519.pub.pem"] = key_bytes

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".recorder-bundle-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "runtime"
        staged.mkdir(mode=0o700)
        for relative, value in contents.items():
            target = staged / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            mode = 0o600 if relative == "credentials.json" else 0o444 if relative.startswith("keys/") else 0o755 if relative.endswith(".sh") else 0o644
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(value)
            target.chmod(mode)
        if destination.exists():
            destination.rmdir()  # Only the already-checked empty destination.
        staged.rename(destination)
    return manifest
