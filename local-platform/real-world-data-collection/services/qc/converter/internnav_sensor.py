"""Strict, side-effect-free sensor decoding and calibrated depth registration.

No MCAP reading, filesystem writes, guessed extrinsics, or approval decisions.
Transforms use column vectors: ``T_rgb_depth @ point_depth`` yields RGB points.
Depth output is uint16 millimetres; zero always denotes an invalid/absent pixel.
"""
from collections import defaultdict, deque
import io
from numbers import Integral
import struct

import numpy as np
from PIL import Image


PNG = b"\x89PNG\r\n\x1a\n"
MAX_PIXELS = 64_000_000


def _get(value, key, default=None):
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def _integer(value, label, minimum=0):
    if isinstance(value, bool) or not isinstance(value, Integral) or value < minimum:
        raise ValueError(f"invalid {label}")
    return int(value)


def stamp_ns(decoded, log_ns):
    """Return a positive, valid ROS header stamp, otherwise the supplied log ns.

    ROS zero stamps are unspecified. No header/log clock-offset correction is
    inferred here; callers must retain the timestamp provenance themselves.
    """
    fallback = _integer(log_ns, "log timestamp")
    stamp = _get(_get(decoded, "header"), "stamp")
    sec, nanosec = _get(stamp, "sec"), _get(stamp, "nanosec")
    if (not isinstance(sec, bool) and not isinstance(nanosec, bool)
            and isinstance(sec, Integral) and isinstance(nanosec, Integral)
            and sec >= 0 and 0 <= nanosec < 1_000_000_000):
        value = int(sec) * 1_000_000_000 + int(nanosec)
        if 0 < value <= np.iinfo(np.int64).max:
            return value
    return fallback


def _dimensions(width, height):
    width, height = _integer(width, "width", 1), _integer(height, "height", 1)
    if width * height > MAX_PIXELS:
        raise ValueError("image exceeds pixel limit")
    return width, height


def _blob(msg):
    try:
        value = bytes(_get(msg, "data", b""))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid image payload") from exc
    if not value:
        raise ValueError("empty image payload")
    return value


def _raw_array(msg, dtype, channels=1):
    width, height = _dimensions(_get(msg, "width"), _get(msg, "height"))
    dtype = np.dtype(dtype)
    step = _integer(_get(msg, "step"), "step", 1)
    pixel_bytes = dtype.itemsize * channels
    if step < width * pixel_bytes:
        raise ValueError("image step is smaller than one pixel row")
    blob = _blob(msg)
    if len(blob) != step * height:
        raise ValueError("image payload size does not match height * step")
    shape = (height, width) if channels == 1 else (height, width, channels)
    strides = (step, pixel_bytes) if channels == 1 else (step, pixel_bytes, dtype.itemsize)
    return np.ndarray(shape, dtype=dtype, buffer=blob, strides=strides)


def _millimetres(metres):
    values = np.asarray(metres, dtype=np.float64) * 1000.0
    result = np.zeros(values.shape, dtype=np.uint16)
    valid = np.isfinite(values) & (values > 0) & (values <= 65535)
    result[valid] = np.rint(values[valid]).astype(np.uint16)
    return result


def raw_depth_mm(msg):
    """Decode ROS 16UC1 (mm) or 32FC1 (metres), respecting row padding/endian."""
    encoding = str(_get(msg, "encoding", "")).upper()
    endian = _get(msg, "is_bigendian", 0)
    if endian not in (False, True, 0, 1):
        raise ValueError("invalid is_bigendian")
    prefix = ">" if endian else "<"
    if encoding == "16UC1":
        return _raw_array(msg, prefix + "u2").astype(np.uint16, copy=True)
    if encoding == "32FC1":
        return _millimetres(_raw_array(msg, prefix + "f4"))
    raise ValueError("unsupported depth encoding: " + encoding)


def _png_u16(blob):
    if len(blob) < 26 or not blob.startswith(PNG) or blob[12:16] != b"IHDR":
        raise ValueError("invalid depth PNG")
    # Refuse 8-bit and multi-channel PNG masquerading as a depth encoding.
    if blob[24] != 16 or blob[25] != 0:
        raise ValueError("depth PNG must be 16-bit grayscale")
    try:
        with Image.open(io.BytesIO(blob)) as image:
            _dimensions(*image.size)
            image.verify()
        with Image.open(io.BytesIO(blob)) as image:
            values = np.asarray(image)
            if values.ndim != 2 or values.dtype.kind not in "ui":
                raise ValueError("invalid depth PNG pixels")
            return values.astype(np.uint16, copy=True)
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("corrupt depth PNG") from exc


def compressed_depth_mm(msg):
    """Decode 16UC1 PNG and ROS 32FC1 compressedDepth inverse-depth PNG.

    ROS ConfigHeader is little-endian int32 format + float32 A/B (12 bytes).
    For nonzero inverse pixel q: z_metres = A / (q - B). The upstream codec is
    ros-perception/image_transport_plugins/compressed_depth_image_transport.
    RVL and unknown encodings are deliberately rejected instead of guessed.
    """
    format_text = str(_get(msg, "format", ""))
    encoding = format_text.split(";", 1)[0].strip().upper()
    if encoding not in {"16UC1", "32FC1"} or "rvl" in format_text.lower():
        raise ValueError("unsupported compressed depth format: " + format_text)
    suffix = format_text.split(";", 1)[1].strip().lower() if ";" in format_text else ""
    if suffix not in {"", "png", "compresseddepth", "compresseddepth png"}:
        raise ValueError("unsupported compressed depth codec: " + format_text)
    blob = _blob(msg)
    offset = 0 if blob.startswith(PNG) else 12 if blob[12:20] == PNG else -1
    if offset < 0:
        raise ValueError("depth payload is not PNG with an optional 12-byte ROS header")
    values = _png_u16(blob[offset:])
    if encoding == "16UC1":
        if offset and struct.unpack("<i", blob[:4])[0] not in (-1, 0):
            raise ValueError("unknown compressedDepth header format")
        return values
    if offset != 12:
        raise ValueError("32FC1 compressedDepth requires the 12-byte A/B header")
    mode, a, b = struct.unpack("<iff", blob[:12])
    if mode != 0 or not np.isfinite(a) or not np.isfinite(b) or a <= 0:
        raise ValueError("invalid inverse-depth A/B header")
    denom = values.astype(np.float64) - b
    depth = np.zeros(values.shape, dtype=np.float64)
    valid = (values != 0) & (denom > 0)
    np.divide(a, denom, out=depth, where=valid)
    return _millimetres(depth)


def rgb_jpeg(msg, schema_name):
    """Return validated existing JPEG bytes, or encode decoded RGB to JPEG."""
    schema = str(schema_name).rsplit("/", 1)[-1]
    if schema == "CompressedImage":
        if "compresseddepth" in str(_get(msg, "format", "")).lower():
            raise ValueError("depth message is not an RGB image")
        blob = _blob(msg)
        try:
            with Image.open(io.BytesIO(blob)) as source:
                _dimensions(*source.size)
                kind = source.format
                if kind not in {"JPEG", "PNG"}:
                    raise ValueError("unsupported compressed RGB codec")
                source.verify()
            # Decode as well: JPEG verify alone does not catch all truncations.
            with Image.open(io.BytesIO(blob)) as source:
                source.load()
                if kind == "JPEG":
                    return blob
                image = source.convert("RGB")
        except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
            raise ValueError("corrupt RGB image") from exc
    elif schema == "Image":
        encoding = str(_get(msg, "encoding", "")).lower()
        channels = {"rgb8": 3, "bgr8": 3, "rgba8": 4, "bgra8": 4, "mono8": 1}.get(encoding)
        if channels is None:
            raise ValueError("unsupported raw RGB encoding: " + encoding)
        array = _raw_array(msg, "u1", channels)
        if encoding in {"bgr8", "bgra8"}:
            array = array[..., [2, 1, 0]]
        elif channels == 4:
            array = array[..., :3]
        image = Image.fromarray(np.ascontiguousarray(array)).convert("RGB")
    else:
        raise ValueError("unsupported RGB schema: " + str(schema_name))
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=95, subsampling=0)
    return output.getvalue()


def _frame(value):
    if not isinstance(value, str) or not value.strip().lstrip("/"):
        raise ValueError("TF frame is empty")
    return value.strip().lstrip("/")


def _transform(value):
    translation, rotation = _get(value, "translation"), _get(value, "rotation")
    try:
        t = np.array([_get(translation, key) for key in ("x", "y", "z")], dtype=np.float64)
        q = np.array([_get(rotation, key) for key in ("x", "y", "z", "w")], dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid TF numeric values") from exc
    norm = np.linalg.norm(q)
    if not np.isfinite(t).all() or not np.isfinite(q).all() or not np.isfinite(norm) or abs(norm - 1) > 1e-3:
        raise ValueError("TF quaternion is not a finite unit quaternion")
    x, y, z, w = q / norm
    matrix = np.eye(4)
    matrix[:3, :3] = [[1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w)],
                     [2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w)],
                     [2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y)]]
    matrix[:3, 3] = t
    return matrix


class StaticTFGraph:
    """Static TF only; ambiguous child edges cannot be used by resolve().

    Unrelated conflicts (e.g. head driver vs URDF) do not invalidate a clean
    chassis chain. Adding later evidence can invalidate previously valid
    chains, so collect all static batches before using their transforms.
    """
    def __init__(self):
        self._edges = {}
        self._parents = {}
        self.conflicts = {}

    def add(self, decoded_tfmsg):
        transforms = _get(decoded_tfmsg, "transforms")
        if transforms is None:
            raise ValueError("TF message has no transforms")
        for value in transforms:
            child = _frame(_get(value, "child_frame_id"))
            try:
                parent = _frame(_get(_get(value, "header"), "frame_id"))
                if parent == child:
                    raise ValueError("self-referential TF")
                matrix = _transform(_get(value, "transform"))
                previous = self._parents.get(child)
                if previous is not None and previous != parent:
                    raise ValueError("multiple parents for TF child")
                prior = self._edges.get((parent, child))
                if prior is not None and not np.allclose(prior, matrix, atol=1e-7, rtol=0):
                    raise ValueError("conflicting transforms for the same static TF edge")
                self._parents[child] = parent
                self._edges[(parent, child)] = matrix
            except ValueError as exc:
                self.conflicts[child] = str(exc)
        return self

    def resolve(self, base, target):
        """Return T_base_target; inverse edges are allowed, ambiguity is not."""
        base, target = _frame(base), _frame(target)
        if base == target:
            return np.eye(4)
        graph = defaultdict(list)
        for (parent, child), matrix in self._edges.items():
            if child in self.conflicts:
                continue
            graph[parent].append((child, matrix))
            graph[child].append((parent, np.linalg.inv(matrix)))
        seen = {base: np.eye(4)}
        todo = deque([(base, None)])
        cycle = False
        while todo:
            frame, predecessor = todo.popleft()
            for neighbor, matrix in graph[frame]:
                if neighbor == predecessor:
                    continue
                if neighbor in seen:
                    cycle = True
                    continue
                seen[neighbor] = seen[frame] @ matrix
                todo.append((neighbor, frame))
        if target not in seen:
            raise ValueError(f"no unambiguous static TF path from {base} to {target}; conflicting children: {sorted(self.conflicts)}")
        if cycle:
            raise ValueError("cycle in static TF component; cannot choose an arbitrary chain")
        return seen[target].copy()


def _camera_info(info):
    if not isinstance(info, dict):
        raise ValueError("CameraInfo must be a dictionary")
    width, height = _dimensions(info.get("width"), info.get("height"))
    try:
        k = np.asarray(info.get("k"), dtype=np.float64).reshape(3, 3)
        d = np.asarray(info.get("d", []), dtype=np.float64).reshape(-1)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid CameraInfo K/D") from exc
    if (not np.isfinite(k).all() or not np.isfinite(d).all() or k[0, 0] <= 0 or k[1, 1] <= 0
            or not np.allclose(k[2], [0, 0, 1], atol=1e-9, rtol=0)
            or abs(k[0, 1]) > 1e-9 or abs(k[1, 0]) > 1e-9):
        raise ValueError("invalid/unsupported CameraInfo intrinsics")
    model = str(info.get("distortion_model", "")).lower()
    counts = {"": {0}, "none": {0}, "plumb_bob": {0, 4, 5},
              "rational_polynomial": {0, 8, 12, 14}, "equidistant": {4}}
    if model not in counts or len(d) not in counts[model]:
        raise ValueError("unsupported distortion model or coefficient count")
    return width, height, k, d, model


def _cv2():
    try:
        import cv2
    except ImportError as exc:
        raise ValueError("nonzero camera distortion requires opencv-python-headless") from exc
    return cv2


def register_depth_to_rgb(depth_mm, depth_info_dict, rgb_info_dict, T_rgb_depth):
    """Reproject metric depth to RGB using real K/D/extrinsics and a Z-buffer.

    T translation is in metres. Output is RGB-camera Z (not depth-camera range),
    nearest positive Z wins, holes remain zero. No interpolation or resizing.
    """
    dw, dh, dk, dd, dm = _camera_info(depth_info_dict)
    rw, rh, rk, rd, rm = _camera_info(rgb_info_dict)
    depth = np.asarray(depth_mm)
    if depth.dtype != np.uint16 or depth.shape != (dh, dw):
        raise ValueError("depth must be uint16 mm matching depth CameraInfo dimensions")
    try:
        transform = np.asarray(T_rgb_depth, dtype=np.float64)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid T_rgb_depth") from exc
    if (transform.shape != (4, 4) or not np.isfinite(transform).all()
            or not np.allclose(transform[3], [0, 0, 0, 1], atol=1e-8, rtol=0)
            or not np.allclose(transform[:3, :3].T @ transform[:3, :3], np.eye(3), atol=1e-6, rtol=0)
            or abs(np.linalg.det(transform[:3, :3]) - 1) > 1e-6):
        raise ValueError("T_rgb_depth must be a finite proper rigid transform")
    result = np.zeros((rh, rw), dtype=np.uint16)
    y, x = np.nonzero(depth)
    if not len(x):
        return result
    uv = np.column_stack((x, y)).astype(np.float64)
    if np.any(dd):
        cv = _cv2()
        method = cv.fisheye.undistortPoints if dm == "equidistant" else cv.undistortPoints
        xy = method(uv.reshape(-1, 1, 2), dk, dd).reshape(-1, 2)
    else:
        xy = (uv - dk[:2, 2]) / np.diag(dk)[:2]
    z = depth[y, x].astype(np.float64) / 1000.0
    points = np.column_stack((xy * z[:, None], z))
    points = points @ transform[:3, :3].T + transform[:3, 3]
    valid = np.isfinite(points).all(axis=1) & (points[:, 2] > 0) & (points[:, 2] <= 65.535)
    points = points[valid]
    if not len(points):
        return result
    if np.any(rd):
        cv = _cv2()
        method = cv.fisheye.projectPoints if rm == "equidistant" else cv.projectPoints
        uv = method(points.reshape(-1, 1, 3), np.zeros(3), np.zeros(3), rk, rd)[0].reshape(-1, 2)
    else:
        uv = points[:, :2] / points[:, 2, None] * np.diag(rk)[:2] + rk[:2, 2]
    valid = np.isfinite(uv).all(axis=1) & (uv[:, 0] >= -0.5) & (uv[:, 0] < rw - 0.5) & (uv[:, 1] >= -0.5) & (uv[:, 1] < rh - 0.5)
    uv, points = uv[valid], points[valid]
    pixels = np.floor(uv + 0.5).astype(np.int64)
    buffer = np.full(rw * rh, np.inf, dtype=np.float64)
    np.minimum.at(buffer, pixels[:, 1] * rw + pixels[:, 0], points[:, 2])
    finite = np.isfinite(buffer)
    result.flat[np.flatnonzero(finite)] = _millimetres(buffer[finite])
    return result


def _depth_pixel(depth_mm, x, y, max_radius=4):
    """Return a deterministic valid depth sample near an RGB pixel.

    Registered RGB/depth images intentionally keep projection holes.  A human
    click can therefore land on a zero pixel even when the selected object has
    nearby measured depth.  We use the closest positive sample in a bounded
    neighbourhood and report its coordinates to the caller; no interpolation
    or fabricated depth is performed.
    """
    depth = np.asarray(depth_mm)
    if depth.dtype != np.uint16 or depth.ndim != 2:
        raise ValueError("depth must be a 2-D uint16 millimetre array")
    try:
        px, py, radius = int(round(float(x))), int(round(float(y))), int(max_radius)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("pixel coordinates must be finite numbers")
    if radius < 0:
        raise ValueError("max_radius must be nonnegative")
    height, width = depth.shape
    if not (0 <= px < width and 0 <= py < height):
        raise ValueError("pixel is outside depth image bounds")
    for distance in range(radius + 1):
        x0, x1 = max(0, px - distance), min(width - 1, px + distance)
        y0, y1 = max(0, py - distance), min(height - 1, py + distance)
        yy, xx = np.nonzero(depth[y0:y1 + 1, x0:x1 + 1])
        if len(xx):
            # Prefer Euclidean distance, then row/column for stable output.
            candidates = sorted(((int((xx[i] + x0 - px) ** 2 + (yy[i] + y0 - py) ** 2),
                                  int(yy[i] + y0), int(xx[i] + x0)) for i in range(len(xx))))
            _, sample_y, sample_x = candidates[0]
            return sample_x, sample_y, int(depth[sample_y, sample_x]), distance
    raise ValueError("no valid depth within max_radius")


def world_point_from_rgb_pixel(depth_mm, rgb_info_dict, T_odom_rgb, x, y, *, max_radius=4):
    """Back-project one RGB click into the recorded odom/world frame.

    ``depth_mm`` must be the registered-to-RGB uint16 image.  Its value is the
    RGB optical-camera Z distance, so calibrated intrinsics unproject the
    selected pixel and ``T_odom_rgb`` (the per-frame camera pose) maps the
    point into odom metres.  The result includes the actual sampled depth
    pixel because sparse registration may require a nearby valid pixel.
    """
    width, height, k, d, model = _camera_info(rgb_info_dict)
    depth_shape = np.asarray(depth_mm).shape
    if depth_shape != (height, width):
        raise ValueError("registered depth dimensions must match RGB CameraInfo")
    sample_x, sample_y, depth_value, search_radius = _depth_pixel(depth_mm, x, y, max_radius)
    if depth_value <= 0:
        raise ValueError("depth value is invalid")
    pixel = np.array([[[float(sample_x), float(sample_y)]]], dtype=np.float64)
    if np.any(d):
        cv = _cv2()
        method = cv.fisheye.undistortPoints if model == "equidistant" else cv.undistortPoints
        normalized = method(pixel, k, d).reshape(2)
        nx, ny = float(normalized[0]), float(normalized[1])
    else:
        nx = (float(sample_x) - float(k[0, 2])) / float(k[0, 0])
        ny = (float(sample_y) - float(k[1, 2])) / float(k[1, 1])
    point_camera = np.array([nx * depth_value / 1000.0,
                             ny * depth_value / 1000.0,
                             depth_value / 1000.0, 1.0], dtype=np.float64)
    try:
        pose = np.asarray(T_odom_rgb, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid T_odom_rgb") from exc
    if (pose.shape != (4, 4) or not np.isfinite(pose).all()
            or not np.allclose(pose[3], [0, 0, 0, 1], atol=1e-8, rtol=0)
            or not np.allclose(pose[:3, :3].T @ pose[:3, :3], np.eye(3), atol=1e-6, rtol=0)
            or abs(np.linalg.det(pose[:3, :3]) - 1) > 1e-6):
        raise ValueError("T_odom_rgb must be a finite proper rigid transform")
    point_odom = pose @ point_camera
    return {
        "world_frame": "odom",
        "coordinate_frame": "odom",
        "coordinate_unit": "meters",
        "world_xyz_m": [float(value) for value in point_odom[:3]],
        "camera_xyz_m": [float(value) for value in point_camera[:3]],
        "depth_mm": int(depth_value),
        "depth_pixel": {"x": int(sample_x), "y": int(sample_y)},
        "click_pixel": {"x": int(round(float(x))), "y": int(round(float(y)))},
        "depth_search_radius_px": int(search_radius),
        "depth_lookup": "exact" if search_radius == 0 else "nearest_valid",
        "depth_source": "registered_rgb_uint16_millimeters",
        "pose_source": "meta/camera_poses.parquet",
        "camera_convention": "optical_x_right_y_down_z_forward",
    }
