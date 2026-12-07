"""Strict static and time-varying TF resolution for InternNav exports.

This module deliberately does not guess a transform when a bag contains two
incompatible descriptions of the same child frame.  Dynamic transforms are
interpolated only between recorded samples (or within the configured small
timing tolerance at an endpoint); extrapolation over a larger gap is rejected.
"""
from __future__ import annotations

from collections import defaultdict
import math

import numpy as np


def _get(value, key, default=None):
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _frame(value):
    value = str(value or "").strip().lstrip("/")
    if not value:
        raise ValueError("TF frame is empty")
    return value


def _stamp(value, fallback=None):
    header = _get(value, "header", value)
    stamp = _get(header, "stamp", header)
    sec = _get(stamp, "sec", None)
    nsec = _get(stamp, "nanosec", _get(stamp, "nsec", None))
    try:
        if sec is not None and nsec is not None:
            result = int(sec) * 1_000_000_000 + int(nsec)
            if result > 0:
                return result
    except (TypeError, ValueError, OverflowError):
        pass
    if fallback is not None and int(fallback) > 0:
        return int(fallback)
    raise ValueError("TF transform has no usable timestamp")


def _matrix(value):
    translation, rotation = _get(value, "translation"), _get(value, "rotation")
    try:
        t = np.array([_get(translation, x) for x in ("x", "y", "z")], dtype=np.float64)
        q = np.array([_get(rotation, x) for x in ("x", "y", "z", "w")], dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid TF numeric values") from exc
    norm = np.linalg.norm(q)
    if not np.isfinite(t).all() or not np.isfinite(q).all() or not np.isfinite(norm) or norm <= 0 or abs(norm - 1) > 1e-3:
        raise ValueError("TF quaternion is not a finite unit quaternion")
    x, y, z, w = q / norm
    out = np.eye(4, dtype=np.float64)
    out[:3, :3] = [[1 - 2 * (y*y + z*z), 2 * (x*y - z*w), 2 * (x*z + y*w)],
                   [2 * (x*y + z*w), 1 - 2 * (x*x + z*z), 2 * (y*z - x*w)],
                   [2 * (x*z - y*w), 2 * (y*z + x*w), 1 - 2 * (x*x + y*y)]]
    out[:3, 3] = t
    return out


def _quat(matrix):
    r = np.asarray(matrix, dtype=np.float64)[:3, :3]
    tr = float(np.trace(r))
    if tr > 0:
        s = math.sqrt(tr + 1.0) * 2
        q = np.array([(r[2, 1] - r[1, 2]) / s, (r[0, 2] - r[2, 0]) / s,
                      (r[1, 0] - r[0, 1]) / s, .25 * s])
    elif r[0, 0] > r[1, 1] and r[0, 0] > r[2, 2]:
        s = math.sqrt(1 + r[0, 0] - r[1, 1] - r[2, 2]) * 2
        q = np.array([.25 * s, (r[0, 1] + r[1, 0]) / s, (r[0, 2] + r[2, 0]) / s, (r[2, 1] - r[1, 2]) / s])
    elif r[1, 1] > r[2, 2]:
        s = math.sqrt(1 + r[1, 1] - r[0, 0] - r[2, 2]) * 2
        q = np.array([(r[0, 1] + r[1, 0]) / s, .25 * s, (r[1, 2] + r[2, 1]) / s, (r[0, 2] - r[2, 0]) / s])
    else:
        s = math.sqrt(1 + r[2, 2] - r[0, 0] - r[1, 1]) * 2
        q = np.array([(r[0, 2] + r[2, 0]) / s, (r[1, 2] + r[2, 1]) / s, .25 * s, (r[1, 0] - r[0, 1]) / s])
    q /= np.linalg.norm(q)
    return q


def _compose(a, b):
    return np.asarray(a) @ np.asarray(b)


def _interp(a, b, fraction):
    """Interpolate translation linearly and rotation using shortest-arc SLERP."""
    qa, qb = _quat(a), _quat(b)
    dot = float(np.dot(qa, qb))
    if dot < 0:
        qb, dot = -qb, -dot
    if dot > .9995:
        q = qa + fraction * (qb - qa)
        q /= np.linalg.norm(q)
    else:
        theta = math.acos(max(-1, min(1, dot)))
        q = (math.sin((1 - fraction) * theta) * qa + math.sin(fraction * theta) * qb) / math.sin(theta)
    x, y, z, w = q
    out = np.eye(4, dtype=np.float64)
    out[:3, :3] = [[1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w)],
                   [2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w)],
                   [2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y)]]
    out[:3, 3] = np.asarray(a)[:3, 3] * (1-fraction) + np.asarray(b)[:3, 3] * fraction
    return out


_HEAD = "camera_head_front_"
_KNOWN_LINK_DEPTH = np.array([.01258, .02, .0123])
_KNOWN_HEAD_COLOR_DEPTH = (
    np.array([.0017259297370910644, -.012215917587280273, .00018224330246448516]),
    np.array([.0017036517855249, -.012245570182800293, -.00014849917590618135]),
    # Device calibrations recorded on EX001 431 and 613 (2026-10-19 / 16).
    np.array([.0015653853416442872, -.012304075241088867, .000007754863239824771]),
    np.array([.0015870922803878785, -.01223346710205078, -.000028031373396515845]),
)

# Recorded EX001 0088 driver calibration, inspected in its 2026-10-24 bags.
# Match the full matrix, not just translation. It connects depth->colour;
# the competing direct URDF edge is superseded exactly as for 431/613.
_RECORDED_0088_DEPTH_COLOR = np.array([
    [0.999996592262991, -0.002301529790896095, 0.0012322430876314156, 0.0016411713361740112],
    [0.0023020984958428002, 0.9999972442290435, -0.0004603008084278626, -0.01231395435333252],
    [-0.0012311802958283329, 0.00046313598480231136, 0.9999991348496952, 9.99935269355774e-05],
    [0., 0., 0., 1.],
])


# Full recorded calibration identical in robot 92 bags from Nov 3 and Nov 4.
# Match recorded edges only; do not synthesize missing transforms.
_RECORDED_0092_DEPTH_COLOR = np.array([
[0.9999862606654963,-0.00014160153176781792,-0.005240079125766403,0.0017067090272903443],
[0.0000847845326460957,0.9999412266028271,-0.01084140911582155,-0.012286194801330566],
[0.005241306308652049,0.01084081588441551,0.9999275000814505,0.00011118385195732116],
[0.,0.,0.,1.],
])

class TemporalTFGraph:
    """A strict graph of static and timestamped dynamic transforms."""

    def __init__(self, *, ex001_head_policy=False, max_gap_ns=60_000_000):
        self.ex001_head_policy = bool(ex001_head_policy)
        self.max_gap_ns = int(max_gap_ns)
        if self.max_gap_ns <= 0:
            raise ValueError("max_gap_ns must be positive")
        self._static = defaultdict(list)       # (parent, child) -> (matrix, metadata)
        self._dynamic = defaultdict(list)      # (parent, child) -> (stamp, matrix)
        self._dynamic_times = {}
        self._parents = {}
        self._conflicts = {}
        self._decisions = []
        self._finalized = False
        self._last_metadata = {}

    def _add_static_one(self, parent, child, matrix, source):
        key = (parent, child)
        self._static[key].append((matrix.copy(), source))
        old = self._parents.get(child)
        if old is None:
            self._parents[child] = parent
        elif old != parent:
            self._conflicts[child] = "multiple parents"

    def add_static(self, decoded):
        transforms = _get(decoded, "transforms")
        if transforms is None:
            raise ValueError("TF message has no transforms")
        for value in transforms:
            child = _frame(_get(value, "child_frame_id"))
            parent = _frame(_get(_get(value, "header"), "frame_id"))
            if parent == child:
                self._conflicts[child] = "self-referential TF"
                continue
            try:
                matrix = _matrix(_get(value, "transform"))
            except ValueError as exc:
                self._conflicts[child] = str(exc)
                continue
            self._add_static_one(parent, child, matrix, "recorded_static")
        self._finalized = False
        return self

    def add_dynamic(self, decoded, log_ns=None):
        transforms = _get(decoded, "transforms")
        if transforms is None:
            raise ValueError("TF message has no transforms")
        for value in transforms:
            child = _frame(_get(value, "child_frame_id"))
            parent = _frame(_get(_get(value, "header"), "frame_id"))
            if parent == child:
                self._conflicts[child] = "self-referential TF"
                continue
            try:
                matrix = _matrix(_get(value, "transform"))
                stamp = _stamp(value, log_ns)
            except ValueError as exc:
                self._conflicts[child] = str(exc)
                continue
            old = self._parents.get(child)
            if old is None:
                self._parents[child] = parent
            elif old != parent:
                self._conflicts[child] = "multiple parents"
            self._dynamic[(parent, child)].append((stamp, matrix))
        self._finalized = False
        return self

    def _head_policy(self):
        if not self.ex001_head_policy:
            return
        for (parent, child), values in list(self._static.items()):
            if not child.startswith(_HEAD) or not values:
                continue
            if child == "camera_head_front_depth_frame" and parent == "camera_head_front_link":
                known = [v for v in values if np.allclose(v[0][:3, 3], _KNOWN_LINK_DEPTH, atol=2e-5)]
                rejected = [v for v in values if not np.allclose(v[0][:3, 3], _KNOWN_LINK_DEPTH, atol=2e-5)]
                if known:
                    self._static[(parent, child)] = [(known[-1][0], "EX001_verified_link_depth")]
                    for _, src in rejected:
                        self._decisions.append({"action": "rejected", "edge": [parent, child], "reason": "EX001_link_depth_nonzero_policy", "source": src})
                    self._decisions.append({"action": "selected", "edge": [parent, child], "reason": "EX001_verified_link_depth", "translation": _KNOWN_LINK_DEPTH.tolist()})
                else:
                    self._static[(parent, child)] = []
                    self._conflicts[child] = "EX001 link-depth transform is not a verified mount"
                    self._decisions.extend({"action": "rejected", "edge": [parent, child], "reason": "EX001_unverified_link_depth", "source": src} for _, src in values)
            if child == "camera_head_front_color_frame" and parent == "camera_head_front_link":
                # This URDF direct edge is superseded by the measured depth→color
                # calibration whenever that calibrated edge is present.
                depth_key = ("camera_head_front_depth_frame", "camera_head_front_color_frame")
                if self._static.get(depth_key):
                    for _, src in values:
                        self._decisions.append({"action": "rejected", "edge": [parent, child], "reason": "EX001_prefer_depth_color_calibration", "source": src})
                    self._static[(parent, child)] = []
                    self._conflicts.pop(child, None)
            if child == "camera_head_front_color_frame" and parent == "camera_head_front_depth_frame":
                known = [v for v in values if any(np.allclose(v[0][:3, 3], t, atol=2e-5) for t in _KNOWN_HEAD_COLOR_DEPTH)
                         or any(np.allclose(v[0], recorded, atol=1e-7, rtol=0) for recorded in (_RECORDED_0088_DEPTH_COLOR, _RECORDED_0092_DEPTH_COLOR))]
                if known:
                    self._static[(parent, child)] = [(known[-1][0], "EX001_verified_depth_color")]
                    self._conflicts.pop(child, None)
                    self._decisions.append({"action": "selected", "edge": [parent, child], "reason": "EX001_verified_depth_color"})
                else:
                    self._static[(parent, child)] = []
                    self._conflicts[child] = "EX001 depth-color transform is not a verified calibration"
                    self._decisions.extend({"action": "rejected", "edge": [parent, child], "reason": "EX001_unverified_depth_color", "source": src} for _, src in values)
        # Apply this after candidate selection so input batch ordering cannot
        # accidentally retain the competing URDF direct edge.
        preferred = ("camera_head_front_depth_frame", "camera_head_front_color_frame")
        direct = ("camera_head_front_link", "camera_head_front_color_frame")
        if self._static.get(preferred) and self._static.get(direct):
            for _, src in self._static[direct]:
                self._decisions.append({"action": "rejected", "edge": list(direct), "reason": "EX001_prefer_depth_color_calibration", "source": src})
            self._static[direct] = []
            self._conflicts.pop(direct[1], None)

    def finalize(self):
        self._head_policy()
        for key, values in self._static.items():
            if len(values) > 1:
                matrices = [v[0] for v in values]
                if not all(np.allclose(matrices[0], m, atol=1e-7, rtol=0) for m in matrices[1:]):
                    self._conflicts[key[1]] = "conflicting static transforms for edge"
        for key, values in self._dynamic.items():
            values.sort(key=lambda item: item[0])
            self._dynamic_times[key] = [item[0] for item in values]
            if any(a == b and not np.allclose(x, y, atol=1e-7, rtol=0) for (a, x), (b, y) in zip(values, values[1:])):
                self._conflicts[key[1]] = "conflicting dynamic transforms at timestamp"
        self._finalized = True
        return self

    def _dynamic_at(self, key, timestamp_ns, tolerance_ns):
        values = self._dynamic.get(key, [])
        if timestamp_ns is None or not values:
            raise ValueError("dynamic TF requires timestamp")
        # finalize() sorts every dynamic edge once. Re-sorting thousands of TF
        # samples for every camera/frame made long real recordings effectively
        # quadratic; retain a defensive sort only for direct pre-finalize use.
        if not self._finalized:
            values = sorted(values, key=lambda x: x[0])
            times = [x[0] for x in values]
        else:
            times = self._dynamic_times.get(key)
            if times is None:
                times = [x[0] for x in values]
        i = int(np.searchsorted(times, timestamp_ns))
        if i < len(values) and times[i] == timestamp_ns:
            return values[i][1].copy(), 0
        if i == 0:
            delta = times[0] - timestamp_ns
            if delta > tolerance_ns: raise ValueError("timestamp precedes dynamic TF samples")
            return values[0][1].copy(), delta
        if i == len(values):
            delta = timestamp_ns - times[-1]
            if delta > tolerance_ns: raise ValueError("timestamp exceeds dynamic TF samples")
            return values[-1][1].copy(), delta
        left, right = values[i-1], values[i]
        gap = right[0] - left[0]
        if gap > self.max_gap_ns:
            raise ValueError("dynamic TF gap exceeds tolerance")
        return _interp(left[1], right[1], (timestamp_ns-left[0])/gap), max(timestamp_ns-left[0], right[0]-timestamp_ns)

    def _edges(self, timestamp_ns, tolerance_ns):
        edges = []
        for (parent, child), values in self._static.items():
            # A /tf stream for the same edge supersedes its static duplicate;
            # retaining both would create two indistinguishable graph paths.
            if child in self._conflicts or not values or (parent, child) in self._dynamic:
                continue
            matrix, source = values[-1]
            edges.append((parent, child, matrix, False, source, None))
        for key in self._dynamic:
            if key[1] in self._conflicts:
                continue
            try:
                matrix, delta = self._dynamic_at(key, timestamp_ns, tolerance_ns)
            except ValueError:
                continue
            edges.append((key[0], key[1], matrix, True, "recorded_dynamic", delta))
        return edges

    def resolve(self, base, target, timestamp_ns=None, tolerance_ns=None):
        if not self._finalized: self.finalize()
        base, target = _frame(base), _frame(target)
        tolerance_ns = self.max_gap_ns if tolerance_ns is None else int(tolerance_ns)
        graph = defaultdict(list)
        for parent, child, matrix, dynamic, source, delta in self._edges(timestamp_ns, tolerance_ns):
            graph[parent].append((child, matrix, dynamic, source, delta, [parent, child]))
            graph[child].append((parent, np.linalg.inv(matrix), dynamic, source, delta, [child, parent]))
        found = []
        def walk(frame, transform, seen, dynamic, path, timing):
            if frame == target:
                found.append((transform, dynamic, path, timing)); return
            for neighbor, edge, is_dynamic, source, delta, labels in graph[frame]:
                if neighbor in seen: continue
                walk(neighbor, transform @ edge, seen | {neighbor}, dynamic or is_dynamic, path + [{"parent": labels[0], "child": labels[1], "dynamic": is_dynamic, "source": source}], timing + ([delta] if delta is not None else []))
                if len(found) > 1: return
        walk(base, np.eye(4), {base}, False, [], [])
        if not found:
            raise ValueError(f"no unambiguous TF path from {base} to {target}")
        if len(found) > 1:
            raise ValueError(f"multiple TF paths from {base} to {target}")
        matrix, dynamic, path, timing = found[0]
        self._last_metadata[(base, target)] = {"base": base, "target": target, "dynamic": dynamic,
            "path": path, "max_timing_delta_ns": max(timing or [0]),
            "timing_diagnostics": {"max_delta_ns": max(timing or [0]), "sample_count": len(timing)},
            "policy_decisions": [dict(item) for item in self._decisions]}
        return matrix.copy()

    def chain_metadata(self, base, target):
        key = (_frame(base), _frame(target))
        if key not in self._last_metadata:
            self.resolve(*key)
        result = dict(self._last_metadata[key])
        result["path"] = [dict(edge) for edge in result["path"]]
        result["policy_decisions"] = [dict(item) for item in result.get("policy_decisions", [])]
        return result


__all__ = ["TemporalTFGraph"]
