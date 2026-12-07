"""Names for task-grouped Episode datasets; never rewrite capture timestamps."""
from datetime import datetime
import hashlib
from pathlib import Path
import re


TASK_SLUGS = {
    "PointNav": "pointnav",
    "ObjectNav": "objectnav",
}
EXPORT_LAYOUT = "task-grouped-stable-v2"


def validate_export_date(value):
    """An optional batch label, not a substitute for the source capture date."""
    if value == "":
        return value
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        raise ValueError("export-date must be YYYYMMDD")
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError as exc:
        raise ValueError("export-date must be a valid YYYYMMDD date") from exc
    return value


def _robot_slug(robot_id):
    value = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(robot_id)).strip("_-")[:24]
    return value or "robot"


def dataset_relative_path(task_type, export_date, robot_id, session_id, index, job_id, *, recording_date=None):
    """One stable slot per recording/task/segment; job IDs stay in provenance."""
    date = validate_export_date(export_date)
    if not date:
        raise ValueError("task-grouped layout requires an export date")
    storage_date = validate_export_date(recording_date if recording_date is not None else date)
    if not storage_date:
        raise ValueError("task-grouped layout requires a recording date")
    if task_type not in TASK_SLUGS:
        raise ValueError("unsupported Episode task type")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        raise ValueError("segment index must be a nonnegative integer")
    if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{64}", job_id):
        raise ValueError("conversion job ID must be a SHA-256 key")
    source_key = hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:12]
    name = (f"vln_real_robot_{TASK_SLUGS[task_type]}_replay_{date}_"
            f"{_robot_slug(robot_id)}_{source_key}_s{index:04d}_internnav_v2")
    return Path(task_type) / storage_date / name


def assert_output_path(root, path):
    """Reject redirection through symlinks in the shared writable output tree."""
    root = Path(root).absolute()
    path = Path(path).absolute()
    if root.resolve() != root or path.resolve() != path or not path.is_relative_to(root):
        raise ValueError("Episode publication path must stay inside its root without symbolic links")
    return path
