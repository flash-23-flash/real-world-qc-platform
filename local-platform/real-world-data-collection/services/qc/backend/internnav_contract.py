"""Lightweight, content-bound contract for approved InternNav training exports.

This module never imports the converter or its heavy sensor/export dependencies.
Changing any participating source or provenance file invalidates a queued job.
"""
from hashlib import sha256
from pathlib import Path


EXPORT_SCHEMA = "internnav-v2.1"
# Bump for incompatible sensor/label/synchronization semantics, not ordinary
# implementation refactors. Successful exports with the same contract survive
# compatible deployments; queued jobs remain bound to exact dependency bytes.
EXPORT_CONTRACT_REVISION = "ex001-recorded-odom-rgbd-2-dynamic-tf"
CONVERSION_FILES = (
    "internnav_contract.py",
    "mcap_to_internnav.py",
    "internnav_tf.py",
    "internnav_validation.py",
    "internnav_sensor.py",
    "internnav_depth_preview.py",
    "internnav_upstream.py",
    "depth_pixel_goal.py",
    "source_object_goal.py",
    "vendor/navarena_export_contract.py",
    "vendor/navarena_provenance.json",
)


def conversion_dependencies(root=None):
    """Hash actual runtime sources; missing or symlinked dependencies fail closed."""
    directory = Path(root) if root is not None else Path(__file__).parent
    directory = directory.resolve()
    result = {}
    files = CONVERSION_FILES
    converter = directory / "mcap_to_internnav.py"
    if not converter.is_symlink() and converter.is_file() and b"from shared_tags import" in converter.read_bytes():
        files += ("shared_tags.py", "navarena_coarse_tags.py", "real_trajectory_tags.py", "recording_interval.py")
    for name in files:
        path = directory / name
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(directory):
            raise ValueError("InternNav conversion dependency is missing or unsafe: " + name)
        result[name] = sha256(path.read_bytes()).hexdigest()
    return result


def common_training_capabilities(packages):
    """Expose only capabilities shared by every package in an aggregate."""
    capabilities = []
    for package in packages:
        value = package.get("training_capabilities", [])
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError("training_capabilities must be a list of strings")
        capabilities.append(set(value))
    return sorted(set.intersection(*capabilities)) if capabilities else []
