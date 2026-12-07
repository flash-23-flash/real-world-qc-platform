"""Portable robot profile loading for the recorder entrypoint.

The recorder is installed on more than one robot.  Machine-specific values
live in a small JSON profile (or environment variables), never in the Python
implementation.  Secrets are deliberately not part of this file; MinIO
credentials are read from the private ``credentials.json``/environment.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def _env(name: str, default: Any) -> Any:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _boolean(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def profile_path(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    fallback = str(Path(os.environ.get("HOME", "/home/robot")) / "flash" / "auto_pipeline" / "robot_profile.json")
    return Path(os.environ.get("VLN_PROFILE", fallback)).expanduser()


def load_profile(explicit: str | Path | None = None, *, require_file: bool = False) -> dict[str, Any]:
    """Load a profile and apply environment overrides.

    ``require_file`` is useful in production deployment checks.  Development
    and tests can use the safe generic defaults so that the code remains
    portable before a machine profile is installed.
    """
    path = profile_path(explicit)
    data: dict[str, Any] = {}
    if path.is_file():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(f"robot profile must be a JSON object: {path}")
        data = loaded
    elif require_file:
        raise FileNotFoundError(f"robot profile not found: {path}")

    recorder = data.get("recorder") if isinstance(data.get("recorder"), dict) else {}
    minio = data.get("minio") if isinstance(data.get("minio"), dict) else {}
    storage_policy = data.get('storage_policy') if isinstance(data.get('storage_policy'), dict) else {}
    profile: dict[str, Any] = {
        "profile_path": str(path),
        "robot_id": str(_env("VLN_ROBOT_ID", data.get("robot_id", "robot"))),
        "pipeline_root": str(_env("VLN_PIPELINE_ROOT", data.get("pipeline_root", str(path.parent)))),
        "output_root": str(_env("VLN_RECORD_OUTPUT", data.get("output_root", "/home/robot/flash/recordings_auto"))),
        "recorder": {
            "host": str(_env("VLN_RECORD_HOST", recorder.get("host", "127.0.0.1"))),
            "port": int(_env("VLN_RECORD_PORT", recorder.get("port", 8081))),
            "config": str(_env("VLN_RECORDER_CONFIG", recorder.get("config", ""))),
            "task": str(_env("VLN_RECORDER_TASK", recorder.get("task", ""))),
            "storage": str(_env("VLN_RECORD_STORAGE", recorder.get("storage", "mcap"))),
            "all_topics": _boolean(_env('VLN_RECORD_ALL_TOPICS', recorder.get('all_topics', False))),
            "pythonpath": str(_env('VLN_RECORDER_PYTHONPATH', recorder.get('pythonpath', ''))),
        },
        "minio": {
            "endpoint": str(_env("MINIO_ENDPOINT", minio.get("endpoint", ""))),
            "bucket": str(_env("MINIO_BUCKET", minio.get("bucket", "vln-test"))),
            "prefix": str(_env("MINIO_PREFIX", minio.get("prefix", "vln-recordings"))),
            "region": str(_env("MINIO_REGION", minio.get("region", "us-east-1"))),
            "secure": _boolean(_env("MINIO_SECURE", minio.get("secure", False))),
        },
        "ros_container": str(_env("VLN_ROS_CONTAINER", data.get("ros_container", ""))),
        "pipeline_python": str(_env("VLN_PIPELINE_PYTHON", data.get("pipeline_python", ""))),
        "derive_python": str(_env("VLN_DERIVE_PYTHON", data.get("derive_python", "/usr/bin/python3"))),
        'storage_policy': {
            'reserve_gb': float(_env('VLN_DISK_RESERVE_GB', storage_policy.get('reserve_gb',20))),
            'stop_free_gb': float(_env('VLN_DISK_STOP_FREE_GB', storage_policy.get('stop_free_gb',22))),
            'resume_free_gb': float(_env('VLN_DISK_RESUME_FREE_GB', storage_policy.get('resume_free_gb',25))),
            'max_backlog_gb': float(_env('VLN_DISK_MAX_BACKLOG_GB', storage_policy.get('max_backlog_gb',50))),
            'max_session_gb': float(_env('VLN_DISK_MAX_SESSION_GB', storage_policy.get('max_session_gb',0))),
            'disk_only': _boolean(_env('VLN_DISK_ONLY', storage_policy.get('disk_only', False))),
        },
        'receipt_public_key': str(_env('VLN_CPFS_RECEIPT_PUBLIC_KEY', data.get('receipt_public_key',str(path.parent/'keys/cpfs_receipt_ed25519.pub.pem')))),
    }
    return profile


def apply_environment(profile: dict[str, Any]) -> None:
    """Set non-secret runtime defaults without overwriting explicit env vars."""
    os.environ.setdefault("VLN_ROBOT_ID", profile["robot_id"])
    os.environ.setdefault("VLN_PIPELINE_ROOT", profile["pipeline_root"])
    os.environ.setdefault("VLN_RECORD_OUTPUT", profile["output_root"])
    os.environ.setdefault("VLN_RECORD_HOST", profile["recorder"]["host"])
    os.environ.setdefault("VLN_RECORD_PORT", str(profile["recorder"]["port"]))
    for key, field in (("MINIO_ENDPOINT", "endpoint"), ("MINIO_BUCKET", "bucket"),
                       ("MINIO_PREFIX", "prefix"), ("MINIO_REGION", "region")):
        value = profile["minio"].get(field)
        if value:
            os.environ.setdefault(key, str(value))
    os.environ.setdefault("MINIO_SECURE", "1" if profile["minio"].get("secure") else "0")
    os.environ.setdefault('VLN_CPFS_RECEIPT_PUBLIC_KEY', profile['receipt_public_key'])
