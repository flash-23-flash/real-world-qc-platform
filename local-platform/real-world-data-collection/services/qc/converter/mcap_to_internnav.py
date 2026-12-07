#!/usr/bin/env python3
"""Read-only EX001 MCAP -> pinned NavArena InternNav v2.1 per approved segment.

No EX002 template is used. Unknown transforms remain nullable, not identity
matrices. Schema readability is separate from metric/pixel supervision readiness.
"""
from __future__ import annotations

import argparse
import bisect
from collections import defaultdict
from dataclasses import replace
import hashlib
import io
import json
import math
from pathlib import Path
import re
import time

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from PIL import Image
from mcap.reader import make_reader
from mcap_ros2.decoder import DecoderFactory

from internnav_upstream import upstream
from internnav_sensor import (stamp_ns, raw_depth_mm,
    compressed_depth_mm, rgb_jpeg, register_depth_to_rgb,
    world_point_from_rgb_pixel)
from internnav_tf import TemporalTFGraph
from internnav_depth_preview import DepthPreviewWriter, depth_frame_stats

NS = 1_000_000_000
MAGIC = b'\x89MCAP0\r\n'
SCHEMA = 'internnav-v2.1'
# Pixel goals may be present on a reviewed frame, but the exporter still does
# not claim full-episode pixel supervision; unsupported capabilities therefore
# retain this declaration even when the optional point is applied.
UNSUPPORTED = ['pixel_goal', 'critic', 'expert_global_plan']


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n', encoding='utf-8')


def save_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n' for row in rows), encoding='utf-8')


def episode_stats(api, rows, cameras):
    """Include pixel placeholders for uncalibrated cameras without pose stats."""
    stats = api._episode_stats(0, rows, [c['view'] for c in cameras if c['transform'] is not None])
    for camera in cameras:
        if camera['transform'] is None:
            for prefix in ('goal.', 'relative_goal_frame_id.'):
                key = prefix + camera['view'].name
                stats['stats'][key] = api._numeric_stats(np.asarray([row[key] for row in rows], dtype=np.float64))
    return stats


def source_inventory(session):
    files = sorted((session / 'raw/bag').glob('*.mcap'))
    if not files:
        raise ValueError('no MCAP files in session/raw/bag')
    topics, starts, ends, signatures = {}, [], [], []
    for path in files:
        with path.open('rb') as handle:
            if handle.read(8) != MAGIC:
                raise ValueError('MCAP header invalid: ' + path.name)
            handle.seek(-8, 2)
            if handle.read(8) != MAGIC:
                raise ValueError('MCAP not fully closed: ' + path.name)
            handle.seek(0)
            summary = make_reader(handle).get_summary()
        if summary is None or summary.statistics is None:
            raise ValueError('MCAP summary/statistics missing: ' + path.name)
        starts.append(summary.statistics.message_start_time)
        ends.append(summary.statistics.message_end_time)
        for cid, channel in summary.channels.items():
            if summary.statistics.channel_message_counts.get(cid, 0):
                typ = summary.schemas[channel.schema_id].name
                if channel.topic in topics and topics[channel.topic] != typ:
                    raise ValueError('topic type changed across split MCAP')
                topics[channel.topic] = typ
        stat = path.stat()
        signatures.append((str(path), stat.st_size, stat.st_mtime_ns))
    return files, topics, min(starts), max(ends), signatures


def messages(files, topics, start=None, end=None):
    factory = DecoderFactory()
    decoders = {}
    for path in files:
        with path.open('rb') as stream:
            reader = make_reader(stream)
            for schema, channel, message in reader.iter_messages(topics=list(topics), start_time=start, end_time=end):
                key = (schema.name, schema.data, channel.message_encoding)
                if key not in decoders:
                    decoders[key] = factory.decoder_for(channel.message_encoding, schema)
                decode = decoders[key]
                if decode is None:
                    raise ValueError('unsupported ROS encoding: ' + channel.topic)
                yield channel.topic, schema.name, message, decode(message.data)


def camera_info(message):
    return {'width': int(message.width), 'height': int(message.height),
            'k': list(map(float, message.k)), 'd': list(map(float, message.d)),
            'p': list(map(float, message.p)), 'r': list(map(float, message.r)),
            'distortion_model': str(message.distortion_model), 'frame_id': str(message.header.frame_id).lstrip('/')}


def read_signals(files, topics, *, ex001_head_policy=False):
    selected = [key for key, typ in topics.items()
                if typ == 'sensor_msgs/msg/CameraInfo' or key in {'/odom', '/tf_static', '/tf'}]
    infos, odom, graph, frames = {}, {}, TemporalTFGraph(
        ex001_head_policy=ex001_head_policy), set()
    for topic, typ, message, decoded in messages(files, selected):
        if topic == '/tf_static':
            graph.add_static(decoded)
        elif topic == '/tf':
            graph.add_dynamic(decoded, message.log_time)
        elif topic == '/odom':
            pose, twist = decoded.pose.pose, decoded.twist.twist
            row = np.asarray([pose.position.x, pose.position.y, pose.position.z,
                pose.orientation.x, pose.orientation.y, pose.orientation.z, pose.orientation.w,
                twist.linear.x, twist.angular.z], dtype=np.float64)
            if not np.isfinite(row).all() or not 0.99 < np.linalg.norm(row[3:7]) < 1.01:
                raise ValueError('invalid recorded odometry state/quaternion')
            row[3:7] /= np.linalg.norm(row[3:7])
            ts = stamp_ns(decoded, message.log_time)
            if ts in odom and not np.allclose(odom[ts], row, atol=1e-8):
                raise ValueError('conflicting odometry at the same timestamp')
            odom[ts] = row
            frames.add((str(decoded.header.frame_id).lstrip('/'), str(decoded.child_frame_id).lstrip('/')))
        elif typ == 'sensor_msgs/msg/CameraInfo':
            info = camera_info(decoded)
            if topic in infos and infos[topic] != info:
                raise ValueError('camera calibration changes within recording: ' + topic)
            infos[topic] = info
    if len(odom) < 2 or len(frames) != 1:
        raise ValueError('missing or inconsistent /odom samples/coordinate frames')
    world, base = next(iter(frames))
    if world != 'odom':
        raise ValueError('expected recorded odom coordinate frame, found: ' + world)
    graph.finalize()
    stamps = sorted(odom)
    return infos, graph, stamps, np.asarray([odom[t] for t in stamps]), base


def interpolate_odom(stamps, states, timestamp, tolerance):
    index = bisect.bisect_left(stamps, timestamp)
    if index < len(stamps) and stamps[index] == timestamp:
        return states[index].copy()
    if index == 0 or index == len(stamps):
        nearest = min(max(index, 0), len(stamps)-1)
        return states[nearest].copy() if abs(stamps[nearest]-timestamp) <= tolerance else None
    left, right = stamps[index-1], stamps[index]
    if timestamp-left > tolerance or right-timestamp > tolerance:
        # Use a real measurement inside the same synchronization tolerance;
        # never interpolate across a missing/late bracket endpoint. This also
        # matches the existing nearest-measurement policy at recording edges.
        nearest = index-1 if timestamp-left <= right-timestamp else index
        return states[nearest].copy() if abs(stamps[nearest]-timestamp) <= tolerance else None
    ratio = (timestamp-left) / (right-left)
    value = (1-ratio) * states[index-1] + ratio * states[index]
    qa, qb = states[index-1, 3:7], states[index, 3:7]
    if np.dot(qa, qb) < 0:
        qb = -qb
    quaternion = (1-ratio)*qa + ratio*qb
    if np.linalg.norm(quaternion) < 1e-8:
        raise ValueError('invalid interpolated quaternion')
    value[3:7] = quaternion / np.linalg.norm(quaternion)
    return value


def odometry_alignment(stamps, timestamp, tolerance):
    """Explicit provenance for both interpolation and bounded nearest matching."""
    index = bisect.bisect_left(stamps, timestamp)
    if index < len(stamps) and stamps[index] == timestamp:
        sources, method = [stamps[index]], 'exact_recorded'
    elif 0 < index < len(stamps) and max(timestamp-stamps[index-1], stamps[index]-timestamp) <= tolerance:
        sources, method = [stamps[index-1], stamps[index]], 'interpolated_recorded_bracket'
    else:
        candidates = [i for i in [index-1, index] if 0 <= i < len(stamps)]
        nearest = min(candidates, key=lambda i: abs(stamps[i]-timestamp))
        if abs(stamps[nearest]-timestamp) > tolerance:
            raise ValueError('odometry alignment outside synchronization tolerance')
        sources, method = [stamps[nearest]], 'nearest_recorded'
    return {'timestamp_ns': int(timestamp), 'method': method,
            'source_timestamps_ns': list(map(int, sources)),
            'maximum_source_delta_ms': max(abs(t-timestamp) for t in sources)/1e6}


def is_depth(topic):
    return 'depth' in topic.lower()


def choose_images(topics):
    return [key for key, typ in topics.items() if typ in {'sensor_msgs/msg/Image', 'sensor_msgs/msg/CompressedImage'}]


def priority(topic):
    return (0 if 'head_front' in topic else 1 if 'chassis_front' in topic else 2 if 'chest_front' in topic else 3, topic)


def collect_images(files, selected, start, end, period, *, anchor_topic=None, ex002=False):
    # Keep the nearest two messages per 5Hz header-time bin, not an entire bag
    # in RAM. Only output anchors are clipped by the approved log-time window.
    # Other cameras need the already-read +/-1s transport context: a depth
    # message can arrive after Nav_Stop even though its acquisition timestamp
    # matches an in-window RGB anchor. Header-time tolerance remains unchanged.
    bins = defaultdict(lambda: defaultdict(list))
    for topic, typ, msg, decoded in messages(files, selected, start-NS, end+NS):
        if (anchor_topic is None or topic == anchor_topic) and not start <= msg.log_time <= end:
            continue
        ts = stamp_ns(decoded, msg.log_time)
        index = round((ts-start)/period)
        if index < -1 or ts > end+period:
            continue
        rank = abs(ts - (start + index*period))
        current = bins[topic][index]
        keep = 8 if ex002 and topic == anchor_topic else 2
        if len(current) >= keep and rank >= current[-1][0]:
            continue
        # Retain compact payload bytes rather than a generated ROS uint8 list.
        image = {'header': {'frame_id': str(decoded.header.frame_id).lstrip('/')},
                 'data': bytes(decoded.data)}
        for key in ('width', 'height', 'encoding', 'step', 'is_bigendian', 'format'):
            if hasattr(decoded, key):
                image[key] = getattr(decoded, key)
        item = {'timestamp': ts, 'log_time': msg.log_time, 'type': typ, 'message': image}
        current.append((rank, item))
        current.sort(key=lambda entry: (entry[0], entry[1]['timestamp']))
        del current[keep:]
    # EX002 ROS CompressedImage can contain Annex-B access units rather than JPEGs.
    # Decode in source order from the beginning, preserving PTS/log-time pairing.
    video={}
    for topic, groups in bins.items():
        items=[item for group in groups.values() for _,item in group]
        kinds={str(item['message'].get('format','')).strip().lower() for item in items}
        if kinds & {'h264','h265','hevc'}:
            if len(kinds)!=1: raise ValueError(f'{topic}: mixed video codecs')
            video[topic]=(kinds.pop(),items)
    if video:
        import ex002_h26x as codec
        if hashlib.sha256(Path(codec.__file__).read_bytes()).hexdigest() != 'a37bd5365598a44c444fcaa0f8dabdaf7a5a011404499d4ef342548fce1d1e18':
            raise ValueError('EX002 video adapter differs from pinned version')
        decoders={topic:(codec.H264Decoder if kind=='h264' else codec.H265Decoder)(topic) for topic,(kind,_) in video.items()}
        wanted={topic:{(i['timestamp'],i['log_time']):i for i in items} for topic,(_,items) in video.items()}
        def take(topic, frames):
            for f in frames:
                item=wanted[topic].pop((f.timestamp_ns,f.log_timestamp_ns),None)
                if item is None: continue
                out=io.BytesIO();Image.fromarray(f.rgb).save(out,format='JPEG',quality=95,subsampling=0)
                item['message'].update(data=out.getvalue(),format='jpeg')
                item['source_video_codec']=decoders[topic].statistics['codec']
        for topic,typ,msg,decoded in messages(files,video,end=end+NS):
            ts=stamp_ns(decoded,msg.log_time)
            take(topic,decoders[topic].feed(decoded.data,ts,log_timestamp_ns=msg.log_time,
                frame_id=decoded.header.frame_id,timestamp_source='header' if stamp_ns(decoded,0)>0 else 'log'))
        for topic,dec in decoders.items():
            take(topic,dec.flush())
            # Pre-IDR pictures have no pixels. They are never emitted or substituted.
            if wanted[topic]:
                for idx,group in list(bins[topic].items()):
                    bins[topic][idx]=[(rank,i) for rank,i in group if (i['timestamp'],i['log_time']) not in wanted[topic]]
    return bins


def info_for(topic, infos):
    # CameraInfo is published beside the stream at <camera>/<color|depth>/camera_info.
    # Recorder-renamed topics (e.g. /camera_head_front/color/compressed) no longer
    # contain '/image', so key off the color/depth segment first; fall back to the
    # legacy '/image' split for usb_cam-style .../image_raw/compressed views.
    for seg in ('/color/', '/depth/'):
        if seg in topic:
            info = infos.get(topic.split(seg, 1)[0] + seg.rstrip('/') + '/camera_info')
            if info is not None:
                return info
    return infos.get(topic.split('/image', 1)[0] + '/camera_info')


def segment_image_topics(image_topics, bins, infos, anchor_topic):
    """Omit only empty, uncalibrated auxiliary USB views, with an audit trail.

    A topic's presence in the bag summary does not imply it has samples in a
    reviewed segment. Core RGB/depth, calibrated views, the anchor, and partly
    available auxiliary views retain the existing strict synchronization rules.
    """
    selected, omitted = [], []
    anchor_samples = [item for group in bins.get(anchor_topic, {}).values()
                      for _, item in group]
    anchor_end = max((item['log_time'] for item in anchor_samples), default=None)
    for topic in image_topics:
        samples = [item for group in bins.get(topic, {}).values()
                   for _, item in group]
        has_samples = bool(samples)
        auxiliary_usb = bool(re.fullmatch(
            r'/camera[0-9]+/usb_cam[0-9]+/image_raw/(?:image_compressed|compressed)', topic))
        uncalibrated = info_for(topic, infos) is None
        ended_before_segment_end = (
            has_samples and anchor_end is not None and
            max(item['log_time'] for item in samples) < anchor_end - 1.0)
        if (topic != anchor_topic and auxiliary_usb and uncalibrated
                and ((not has_samples) or ended_before_segment_end)):
            omitted.append({'topic': topic, 'role': 'auxiliary_usb',
                'reason': ('uncalibrated_auxiliary_stream_ends_before_segment_end'
                           if ended_before_segment_end else
                           'no_image_samples_in_segment_context'),
                'camera_info_available': False,
                'segment_end_log_time': anchor_end,
                'stream_end_log_time': (max(item['log_time'] for item in samples)
                                        if has_samples else None)})
        else:
            selected.append(topic)
    return selected, omitted


def name_for(topic, frame, occupied):
    name = re.sub(r'[^A-Za-z0-9_]', '_', frame or topic.strip('/'))
    if name in occupied:
        name += '_' + hashlib.sha256(topic.encode()).hexdigest()[:8]
    occupied.add(name)
    return name


def depth_array(item):
    msg = item['message']
    from types import SimpleNamespace
    payload = SimpleNamespace(**msg)
    return raw_depth_mm(payload) if item['type'].endswith('/Image') else compressed_depth_mm(payload)


def jpeg(item):
    from types import SimpleNamespace
    return rgb_jpeg(SimpleNamespace(**item['message']), item['type'])


def _recorded_tf_path(graph, base, target):
    """Inspect bidirectional connectivity, never calculate or accept a pose.

    Match resolve()'s static/dynamic precedence, but retain unavailable dynamic
    edges to recognize timing gaps. Ambiguous or conflicted topology is an
    error, not permission to silently downgrade a camera to an auxiliary view.
    """
    from internnav_tf import _frame
    base, target = _frame(base), _frame(target)
    if not graph._finalized:
        graph.finalize()
    adjacency = defaultdict(list)
    keys = {key for key, values in graph._static.items()
            if values and key not in graph._dynamic}
    keys.update(key for key, values in graph._dynamic.items() if values)
    for key in sorted(keys):
        parent, child = key
        adjacency[parent].append((child, key))
        adjacency[child].append((parent, key))
    paths, pending = [], [(base, {base}, [])]
    while pending and len(paths) < 2:
        frame, seen, path = pending.pop()
        if frame == target:
            paths.append(path)
            continue
        for neighbor, key in adjacency[frame]:
            if neighbor not in seen:
                pending.append((neighbor, seen | {neighbor}, path + [key]))
    if not paths:
        return None
    if len(paths) > 1:
        raise ValueError(f'multiple recorded TF paths from {base} to {target}')
    for _, child in paths[0]:
        if child in graph._conflicts:
            raise ValueError(f'conflicted recorded TF path at {child}: {graph._conflicts[child]}')
    return paths[0]


def _recorded_dynamic_chain(graph, base, target):
    # resolve() remains the sole authority for every frame's actual transform.
    return any(key in graph._dynamic for key in (_recorded_tf_path(graph, base, target) or []))


def make_cameras(image_topics, bins, infos, graph, base, timestamp_ns, tolerance_ns):
    api = upstream()
    cameras, occupied = [], set()
    for topic in sorted((x for x in image_topics if not is_depth(x)), key=priority):
        items = [item for group in bins.get(topic, {}).values() for _, item in group]
        if not items:
            raise ValueError('image topic has no data in approved interval: ' + topic)
        first = min(items, key=lambda item: item['timestamp'])
        frame = first['message']['header']['frame_id']
        with Image.open(io.BytesIO(jpeg(first))) as image:
            width, height = image.size
        info = info_for(topic, infos)
        if info and (info['frame_id'] != frame or (info['width'], info['height']) != (width, height)):
            raise ValueError('RGB CameraInfo frame/dimensions disagree with image: ' + topic)
        name = name_for(topic, None if first.get('source_video_codec') and frame.isdecimal() else frame, occupied)
        error, transform, tf_metadata, pose_mode = None, None, None, None
        try:
            # A temporarily unavailable first dynamic sample is not missing
            # calibration. Preserve the chain identity and filter that frame
            # below instead of silently turning the whole view into null poses.
            transform = graph.resolve(base, frame, timestamp_ns=timestamp_ns,
                                      tolerance_ns=tolerance_ns)
            tf_metadata = graph.chain_metadata(base, frame)
            pose_mode = 'dynamic_tf' if tf_metadata.get('dynamic') else 'static_tf'
        except ValueError as exc:
            error = str(exc)
            if _recorded_dynamic_chain(graph, base, frame):
                pose_mode = 'dynamic_tf'
        prefix = topic.split('/color/', 1)[0] if '/color/' in topic else None
        depth_topics = [key for key in image_topics if prefix and key.startswith(prefix + '/depth/')]
        depth_topic = next((key for key in depth_topics if key.endswith('/image_raw')), None) or (sorted(depth_topics)[0] if depth_topics else None)
        depth_info = info_for(depth_topic, infos) if depth_topic else None
        depth_transform = None
        if depth_info and info:
            try:
                depth_transform = graph.resolve(frame, depth_info['frame_id'],
                                                timestamp_ns=timestamp_ns,
                                                tolerance_ns=tolerance_ns)
            except ValueError:
                pass
        k = info['k'] if info else [None]*9
        # Unknown matrices are temporary NaN only while constructing upstream
        # rows. Before writing, all elements are explicitly replaced with null.
        view = api._CameraView(name=name, height_m=float(transform[2,3]) if transform is not None else 0,
            pitch_deg=0, extrinsic=transform if transform is not None else np.full((4,4), np.nan),
            width=width, height=height, fx=k[0], fy=k[4], cx=k[2], cy=k[5],
            camera_model='fisheye' if info and info['distortion_model']=='equidistant' else 'pinhole',
            distortion_coefficients=tuple(info['d']) if info else (), render_rgb=True, render_depth=bool(depth_topic))
        cameras.append({'view': view, 'topic': topic, 'depth_topic': depth_topic, 'info': info,
            'depth_info': depth_info, 'depth_transform': depth_transform, 'transform': transform,
            'calibration_error': error, 'frame': frame, 'pose_mode': pose_mode,
            'tf_metadata': tf_metadata})
    if not cameras:
        raise ValueError('no RGB camera available')
    return cameras


def _pixel_goal_camera_match(raw_camera, cameras):
    """Resolve a QC pixel annotation to exactly one recorded RGB topic.

    The workbench stores the topic selected in the replay image card.  We
    intentionally accept only exact topic/frame/view matches here: fuzzy
    matching could attach a point from one camera to another camera with a
    similar name and would silently corrupt supervision.
    """
    value = str(raw_camera or '').strip()
    if not value:
        return None
    normalized = value.lstrip('/')
    matches = []
    for camera in cameras:
        view = camera['view']
        candidates = {str(camera.get('topic') or ''), str(camera.get('frame') or ''),
                      str(view.name or '')}
        if value in candidates or normalized in {item.lstrip('/') for item in candidates}:
            matches.append(camera)
    return matches[0] if len(matches) == 1 else None


def _apply_pixel_goal(rows, cameras, annotation, *, start_seconds, sample_hz):
    """Apply one reviewed ObjectNav pixel point to one retained frame.

    A point is useful only when its camera and replay timestamp identify a
    retained RGB frame.  We leave all other rows as the upstream ``[-1, -1]``
    placeholder and return an audit record explaining a non-application; no
    coordinates are propagated across the episode.
    """
    qc_annotation = annotation.get('qc_annotation') or {}
    raw = qc_annotation.get('pixel_goal') if isinstance(qc_annotation, dict) else None
    if raw in (None, ''):
        return {'status': 'missing', 'reason': 'annotation_has_no_pixel_goal'}
    if not isinstance(raw, dict):
        return {'status': 'not_applied', 'reason': 'pixel_goal_is_not_an_object'}
    camera = _pixel_goal_camera_match(raw.get('camera'), cameras)
    if camera is None:
        return {'status': 'not_applied', 'reason': 'camera_does_not_match_recorded_rgb_topic',
                'camera': raw.get('camera')}
    try:
        x, y = float(raw.get('x')), float(raw.get('y'))
        timestamp = float(raw.get('timestamp_s'))
    except (TypeError, ValueError):
        return {'status': 'not_applied', 'reason': 'pixel_goal_requires_numeric_x_y_and_timestamp_s',
                'camera': camera['topic']}
    if not all(math.isfinite(value) for value in (x, y, timestamp)):
        return {'status': 'not_applied', 'reason': 'pixel_goal_contains_nonfinite_value',
                'camera': camera['topic']}
    width, height = int(camera['view'].width), int(camera['view'].height)
    pixel_x, pixel_y = int(round(x)), int(round(y))
    if pixel_x < 0 or pixel_y < 0 or pixel_x >= width or pixel_y >= height:
        return {'status': 'not_applied', 'reason': 'pixel_goal_out_of_rgb_bounds',
                'camera': camera['topic'], 'x': x, 'y': y,
                'image_width': width, 'image_height': height}
    if not rows:
        return {'status': 'not_applied', 'reason': 'episode_has_no_retained_frames',
                'camera': camera['topic']}
    # The replay cursor is relative to the complete recording, whereas the
    # converter rows are relative to the approved segment's first frame.
    candidates = [timestamp - float(start_seconds), timestamp]
    low, high = float(rows[0]['timestamp']), float(rows[-1]['timestamp'])
    target = next((value for value in candidates if low - 1e-6 <= value <= high + 1e-6), None)
    if target is None:
        return {'status': 'not_applied', 'reason': 'pixel_goal_timestamp_outside_approved_segment',
                'camera': camera['topic'], 'timestamp_s': timestamp,
                'segment_window_s': [low, high]}
    index = min(range(len(rows)), key=lambda item: abs(float(rows[item]['timestamp']) - target))
    delta = abs(float(rows[index]['timestamp']) - target)
    # At sample-hz N, a cursor snapshot may fall halfway between retained
    # frames.  Do not silently attach it when the mismatch is larger than one
    # sample period; the QC UI can re-pick at a retained frame if needed.
    tolerance = max(0.5 / float(sample_hz), 0.02)
    if delta > tolerance + 1e-6:
        return {'status': 'not_applied', 'reason': 'pixel_goal_timestamp_has_no_matching_retained_frame',
                'camera': camera['topic'], 'timestamp_s': timestamp,
                'nearest_frame_index': index, 'nearest_delta_s': delta,
                'match_tolerance_s': tolerance}
    view_name = camera['view'].name
    rows[index][f'goal.{view_name}'] = [pixel_x, pixel_y]
    rows[index][f'relative_goal_frame_id.{view_name}'] = int(index)
    return {'status': 'applied', 'source': raw.get('source', 'human'),
            'confidence': raw.get('confidence'), 'camera': camera['topic'],
            'camera_view': view_name, 'x': pixel_x, 'y': pixel_y,
            'timestamp_s': timestamp, 'segment_timestamp_s': target,
            'frame_index': int(index), 'frame_timestamp_s': float(rows[index]['timestamp']),
            'timestamp_delta_s': delta, 'match_tolerance_s': tolerance,
            'image_width': width, 'image_height': height,
            **{key: raw[key] for key in ('sample_id', 'bag_timestamp_ns',
                                         'header_timestamp_ns', 'frame_id',
                                         'coordinate_space') if raw.get(key) is not None}}


def nearest(items, timestamp, tolerance):
    times, values = items
    index = bisect.bisect_left(times, timestamp)
    candidates = [i for i in (index-1, index) if 0 <= i < len(times)]
    if not candidates:
        return None
    best = min(candidates, key=lambda i: abs(times[i]-timestamp))
    return values[best] if abs(times[best]-timestamp) <= tolerance else None


def _dynamic_tf_diagnostics(graph, base, target, timestamp, tolerance):
    """Expose the strict resolver's discarded timing errors for audit only."""
    issues = []
    for key in _recorded_tf_path(graph, base, target) or []:
        parent, frame = key
        if key in graph._dynamic:
            try:
                graph._dynamic_at(key, timestamp, tolerance)
            except ValueError as exc:
                times = [item[0] for item in graph._dynamic[key]]
                position = bisect.bisect_left(times, timestamp)
                nearby = times[max(0, position-1):position+1]
                issues.append({'parent': parent, 'child': frame, 'message': str(exc),
                    'neighbor_timestamps_ns': [int(value) for value in nearby],
                    'neighbor_delta_ms': [(value-timestamp)/1e6 for value in nearby],
                    'max_gap_ms': graph.max_gap_ns/1e6})
    return issues


def select_usable_frames(anchors, image_topics, candidates, odom_times, odom_states,
                         cameras, graph, base, tolerance, *, max_frames=0):
    """Match sensors and recorded dynamic TF before exporting any frame.

    Each selected tuple owns its verified per-camera extrinsics. Never resolve
    them again while writing poses, interpolate across a rejected TF gap, or
    replace an unavailable calibrated pose with null/identity.
    """
    selected, drops, deltas = [], [], []
    synchronized, evaluated = 0, 0
    by_reason = defaultdict(int)
    for index, anchor in enumerate(anchors):
        evaluated += 1
        timestamp = anchor['timestamp']
        state = interpolate_odom(odom_times, odom_states, timestamp, tolerance)
        matches = {topic: nearest(candidates[topic], timestamp, tolerance) for topic in image_topics}
        reasons, extrinsics = [], {}
        if state is None:
            reasons.append({'reason': 'odom_sync', 'message': 'odometry samples outside synchronization tolerance'})
        for topic, item in matches.items():
            if item is None:
                reasons.append({'reason': 'image_sync', 'topic': topic,
                                'message': 'image sample outside synchronization tolerance'})
        if not reasons:
            synchronized += 1
            deltas.extend(abs(item['timestamp']-timestamp)/1e6 for item in matches.values())
            for camera in cameras:
                name = camera['view'].name
                if camera.get('pose_mode') == 'dynamic_tf':
                    try:
                        extrinsics[name] = graph.resolve(base, camera['frame'],
                            timestamp_ns=timestamp, tolerance_ns=tolerance)
                    except ValueError as exc:
                        reasons.append({'reason': 'dynamic_tf', 'camera': name,
                            'frame': camera['frame'], 'message': str(exc),
                            'timing_issues': _dynamic_tf_diagnostics(
                                graph, base, camera['frame'], timestamp, tolerance)})
                elif camera['transform'] is not None:
                    extrinsics[name] = np.asarray(camera['transform'], dtype=np.float64)
        if reasons:
            for reason in {item['reason'] for item in reasons}:
                by_reason[reason] += 1
            drops.append({'anchor_index': index, 'timestamp_ns': int(timestamp),
                          'anchor_log_time_ns': int(anchor['log_time']), 'reasons': reasons})
            continue
        if selected and timestamp <= selected[-1][0]:
            raise ValueError('non-increasing image header stamps')
        selected.append((timestamp, matches, state, extrinsics))
        if max_frames and len(selected) >= max_frames:
            break
    quality = {'anchor_frames': len(anchors), 'evaluated_anchor_frames': evaluated,
        'synchronized_frames': synchronized, 'usable_frames': len(selected),
        'dropped_frames': len(drops), 'dropped_by_reason': dict(by_reason), 'dropped_frame_details': drops,
        'sync_ratio': synchronized/evaluated if evaluated else 0.0,
        'usable_ratio': len(selected)/evaluated if evaluated else 0.0,
        'sync_ratio_scope': 'image_and_odometry_matching_before_tf_filter',
        'usable_ratio_scope': 'image_odometry_and_available_calibrated_tf',
        'maximum_image_sync_delta_ms': max(deltas) if deltas else None,
        'sync_tolerance_ms': tolerance/1e6,
        'frame_limit_reached': bool(max_frames and len(selected) >= max_frames)}
    return selected, quality


def shared_trajectory(stamps, states, zero, start, stop):
    """Classify the recorded segment with the same coverage policy and operator as QC."""
    from real_trajectory_tags import clip_segment, coverage_info, compute_episode_tags

    first = max(0, bisect.bisect_left(stamps, start) - 1)
    last = min(len(stamps), bisect.bisect_right(stamps, stop) + 1)
    points = [{'t': (stamps[i] - zero) / NS, 'x': float(states[i, 0]),
               'y': float(states[i, 1])} for i in range(first, last)]
    lo, hi = (start - zero) / NS, (stop - zero) / NS
    try:
        path, frame = clip_segment([{'frame_id': 'odom', 'points': points}], lo, hi)
    except ValueError as exc:
        return {'status': 'unavailable', 'reason': str(exc)}
    result = compute_episode_tags(path)
    first_t, last_t = path[0]['time'], path[-1]['time']
    return {'status': 'ready', 'tags': {'trajectory_length': result.path_length_bucket,
            'trajectory_type': result.trajectory_type, 'turning_level': result.turn_severity},
            'metrics': {k: result.metrics[k] for k in ('path_length_m', 'turn_event_count',
                       'total_abs_turn_deg') if k in result.metrics},
            'source': {'algorithm': 'NavArena coarse.v1', 'topic': '/odom', 'frame': frame,
                       'scope': 'recorded_task_segment_xy', 'start': first_t, 'stop': last_t,
                       'sampled': False, 'timestamp_basis': 'odom_header_with_bag_fallback',
                       **coverage_info(lo, hi, first_t, last_t)}}


def convert(args):
    started = time.monotonic()
    session, output = args.session.resolve(), args.output.resolve()
    if output == session or output.is_relative_to(session) or session.is_relative_to(output):
        raise ValueError('output must be separate from the recording')
    if output.exists() and any(output.iterdir()):
        raise ValueError('output must be empty; publication replaces outputs only after validation')
    annotation = json.loads(args.annotation_file.read_text(encoding='utf-8')) if args.annotation_file else {}
    episode = json.loads((session / 'episode.json').read_text(encoding='utf-8-sig'))
    episode.update(annotation)
    task = episode.get('task_type') or 'PointNav'
    if task not in {'PointNav', 'ObjectNav'} or not str(episode.get('instruction') or '').strip():
        raise ValueError('reviewed PointNav/ObjectNav instruction required')
    files, topics, zero, bag_end, signatures = source_inventory(session)
    start = zero + round(args.start_seconds*NS)
    end = zero + round(args.end_seconds*NS) if args.end_seconds is not None else bag_end
    if not zero <= start < end <= bag_end+1_000_000:
        raise ValueError('invalid segment bounds')
    robot_id = str(episode.get('robot_id') or '').lower()
    # EX001 has two field identifiers in the recording inventory: the usual
    # ``ex001_robot7`` and the unit recorded as ``381``.  Both use the same
    # verified link-to-depth mount; the depth-to-colour edge is selected by
    # its measured per-unit signature in TemporalTFGraph.  No policy is
    # enabled for an unrelated robot profile.
    ex001_head_policy = (robot_id.startswith('ex001') or 'ex001' in robot_id
                         or robot_id in {'381', 'machine381', '431', 'machine431', '613', 'machine613', '0088', '92', 'machine92'})
    infos, graph, odom_times, odom_states, base = read_signals(
        files, topics, ex001_head_policy=ex001_head_policy)
    image_topics = choose_images(topics)
    period, tolerance = round(NS/args.sample_hz), round(args.sync_tolerance_ms*1e6)
    anchor_topic = sorted((topic for topic in image_topics if not is_depth(topic)),
                          key=priority)[0]
    bins = collect_images(files, image_topics, start, end, period, anchor_topic=anchor_topic, ex002=robot_id.startswith("ex002_"))
    anchors = [group[0][1] for _, group in sorted(bins[anchor_topic].items())
               if group and start <= group[0][1]['log_time'] <= end]
    if not anchors:
        raise ValueError('approved interval has no RGB anchor frames')
    image_topics, omitted_image_topics = segment_image_topics(
        image_topics, bins, infos, anchor_topic)
    cameras = make_cameras(image_topics, bins, infos, graph, base,
                           anchors[0]['timestamp'], tolerance)
    candidates = {}
    for topic in image_topics:
        values = sorted((item for group in bins[topic].values() for _, item in group), key=lambda item: item['timestamp'])
        candidates[topic] = ([item['timestamp'] for item in values], values)
    substitutions = 0
    if robot_id.startswith('ex002_'):
        # Choose an actual in-window anchor from the SAME sampling bin; every
        # candidate must pass the unchanged TF, odometry and all-camera gates.
        original = anchors
        anchors = []
        for _,group in sorted(bins[anchor_topic].items()):
            if not group: continue
            first = group[0][1]
            anchor = first
            for _,candidate in group:
                if not start <= candidate['log_time'] <= end: continue
                good,_ = select_usable_frames([candidate],image_topics,candidates,odom_times,odom_states,
                    cameras,graph,base,tolerance,max_frames=1)
                if good:
                    anchor = candidate; break
            anchors.append(anchor)
            substitutions += int(anchor is not first)
        if len(anchors)!=len(original): raise ValueError('anchor bin coverage changed')
    frames, quality = select_usable_frames(anchors, image_topics, candidates, odom_times, odom_states,
        cameras, graph, base, tolerance, max_frames=args.max_frames)
    if robot_id.startswith('ex002_'):
        quality['same_bin_alternative_anchors'] = substitutions
    if len(frames) < 2:
        raise ValueError('fewer than two synchronized frames with usable calibrated TF: ' + json.dumps(quality))
    odometry_provenance = [dict(frame_index=i, **odometry_alignment(odom_times, frame[0], tolerance))
                           for i, frame in enumerate(frames)]
    quality['odometry_alignment'] = {
        'policy': 'interpolate_close_brackets_else_nearest_recorded_within_tolerance',
        'nearest_recorded_frames': sum(r['method']=='nearest_recorded' for r in odometry_provenance),
        'maximum_source_delta_ms': max(r['maximum_source_delta_ms'] for r in odometry_provenance),
        'provenance_file': 'meta/odometry_alignment.jsonl'}
    # Initialize every dynamic view from an actually retained frame, including
    # when the first reviewed anchor fell in a recorded TF gap.
    for camera in cameras:
        if camera.get('pose_mode') == 'dynamic_tf':
            transform = np.asarray(frames[0][3][camera['view'].name], dtype=np.float64)
            camera.update(transform=transform, calibration_error=None)
            camera['tf_metadata'] = graph.chain_metadata(base, camera['frame'])
            camera['view'] = replace(camera['view'], extrinsic=transform, height_m=float(transform[2, 3]))
    pairs, steps, frame_extrinsics = [], [], []
    reviewed = annotation.get('qc_annotation', {}).get('review', {})
    origin = frames[0][0]
    for timestamp, matches, state, extrinsics in frames:
        step = dict(zip(['position_x','position_y','position_z','rotation_qx','rotation_qy','rotation_qz','rotation_qw','linear_velocity','angular_velocity'], state.tolist()))
        step.update(timestamp=(timestamp-origin)/NS, trajectory_source='recorded_odom',
                    collision=reviewed.get('collision'), stuck=reviewed.get('pause'),
                    timeout=None, bc_weight=1.0 if annotation else None, critic_weight=0.0)
        steps.append(step)
        pairs.append((timestamp, matches))
        frame_extrinsics.append(extrinsics)
    duration = steps[-1]['timestamp']
    path_length = sum(math.dist([a['position_x'],a['position_y'],a['position_z']], [b['position_x'],b['position_y'],b['position_z']]) for a,b in zip(steps,steps[1:]))
    quality.update(has_image=True, duration_s=duration, path_length_m=path_length)
    if (duration < args.min_duration_s or path_length < args.min_path_length_m
            or quality['sync_ratio'] < 0.95 or quality['usable_ratio'] < 0.95):
        raise ValueError('recording fails duration/path/synchronization gates: ' + json.dumps(quality))
    endpoint = steps[-1]
    nav_goal = {f'nav_goal_{key}': endpoint[key] for key in ['position_x','position_y','position_z','rotation_qx','rotation_qy','rotation_qz','rotation_qw']}
    category = episode.get('qc_annotation', {}).get('category')
    goal = {'goal_type': 'object' if task == 'ObjectNav' else 'position', 'goal_object_category': category,
        'goal_object_id': None, 'goals_json': None,
        **{f'goal_position_{axis}': None if task == 'ObjectNav' else endpoint[f'position_{axis}'] for axis in 'xyz'}}
    for index, step in enumerate(steps):
        step.update(arrive=index==len(steps)-1, done=index==len(steps)-1,
            terminal_reason='inferred_reviewed_segment_end' if index==len(steps)-1 else None,
            distance_to_goal_euclidean=math.dist([step['position_x'],step['position_y']], [endpoint['position_x'],endpoint['position_y']]))
    api, views = upstream(), [camera['view'] for camera in cameras]
    rows = api._rows_for_episode(steps=steps, episode_index=0, task_index=0, global_index_start=0,
        camera_views=views, goal_metadata=goal, nav_goal_metadata=nav_goal)
    # The upstream contract writes one static base-pose @ camera-extrinsic
    # matrix.  For a real robot, head/chest joints can move during a segment,
    # so replace those matrices with the timestamped recorded TF result and
    # retain a typed audit sidecar. Extrinsics were verified while selecting
    # usable frames, never replaced with an identity matrix or fabricated values.
    camera_pose_rows = []
    anchor_timestamp_ns = pairs[0][0]
    for camera in cameras:
        if camera['transform'] is None:
            continue
        view = camera['view']
        for frame_index, (timestamp_ns, _) in enumerate(pairs):
            extrinsic = frame_extrinsics[frame_index][view.name]
            base_pose = np.asarray(api._base_pose_matrix(steps[frame_index]), dtype=np.float64)
            pose = base_pose @ extrinsic
            rows[frame_index]['pose.' + view.name] = pose.astype(np.float32).tolist()
            camera_pose_rows.append({
                'episode_index': 0,
                'frame_index': frame_index,
                'camera': view.name,
                'timestamp_ns': int(timestamp_ns),
                'base_pose': base_pose.tolist(),
                'extrinsic': np.asarray(extrinsic, dtype=np.float64).tolist(),
                'pose': pose.tolist(),
            })
    from depth_pixel_goal import apply_depth_pixel_goal
    pixel_goal_provenance = apply_depth_pixel_goal(
        rows, cameras, annotation, pairs, start_seconds=args.start_seconds,
        sample_hz=args.sample_hz, apply_rgb=_apply_pixel_goal, decode_depth=depth_array)
    if pixel_goal_provenance is None:
        pixel_goal_provenance = _apply_pixel_goal(
            rows, cameras, annotation, start_seconds=args.start_seconds,
            sample_hz=args.sample_hz)
    missing = ['lidar','remaining_geodesic_dist_to_goal','clearance_m','pixel_goal','expert_global_plan']
    if pixel_goal_provenance.get('status') == 'applied':
        # ``goal.<camera>`` is now backed by an explicitly reviewed point on
        # one retained frame.  Keep the other supervision gaps declared.
        missing.remove('pixel_goal')
    unsupported = list(UNSUPPORTED)
    for camera in cameras:
        if camera['transform'] is None:
            name = camera['view'].name
            missing.extend(['pose.'+name, 'extrinsic.'+name])
            for row in rows:
                row['pose.'+name] = [[None]*4 for _ in range(4)]
        if camera['info'] is None:
            missing.append('camera_info.'+camera['view'].name)
    if any(camera['transform'] is None or camera['info'] is None for camera in cameras):
        unsupported += ['camera_pose', 'calibrated_rgbd_geometry']
    readiness = {'training_ready': True, 'training_capabilities': ['continuous_control_bc'],
        'training_readiness_scope': 'declared_capabilities_only', 'unsupported_capabilities': unsupported}
    meta = output / 'meta'
    meta.mkdir(parents=True, exist_ok=True)
    data = output / 'data/chunk-000'
    data.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(rows, schema=api._episode_schema(views))
    pq.write_table(table, data / 'episode_000000.parquet', compression='zstd')
    # Metadata stats must reflect float32 values actually stored in Parquet.
    rows = table.to_pylist()
    stats = episode_stats(api, rows, cameras)
    info = api._build_info(total_episodes=1,total_frames=len(rows),total_chunks=1,
        total_images=len(rows)*sum(1+bool(c['depth_topic']) for c in cameras),fps=args.sample_hz,
        splits={'train':'0:1'},camera_views=views,rgb_image_views=views,
        depth_image_views=[c['view'] for c in cameras if c['depth_topic']])
    info['robot_type'] = str(episode.get('robot_id') or 'EX001_real_robot')
    info['navarena_extensions'].update(readiness, source_format='ros2_mcap',data_source='real_robot',
        omitted_image_topics=omitted_image_topics,
        source_robot_model='EX001',source_frame='odom',missing_fields=missing,
        goal_source='reviewed_segment_endpoint_inferred',action_source='odom_twist',
        pixel_goal_provenance=pixel_goal_provenance,
        rendered=False, discrete_action_source='upstream_velocity_pose_compatibility',
        reference_paths={'path':'meta/reference_paths.parquet','key':'episode_index','field':'reference_path',
                         'format':'xyzt','coordinate_frame':'odom','semantics':'recorded_trajectory'},
        upstream=json.loads((Path(__file__).parent/'vendor/navarena_provenance.json').read_text()))
    if camera_pose_rows:
        info['navarena_extensions']['camera_pose_provenance'] = {
            'path': 'meta/camera_poses.parquet',
            'coordinate_frame': 'odom',
            'timestamp_source': 'rgb_header_stamp',
            'anchor_timestamp_ns': int(anchor_timestamp_ns),
            'sync_tolerance_ms': float(args.sync_tolerance_ms),
            'tf_policy_id': 'ex001_head_verified_v1' if ex001_head_policy else 'recorded_tf_strict_v1',
        }
    camera_rows = []
    depth_preview = DepthPreviewWriter(output)
    depth_sources = {}
    world_coordinate_done = pixel_goal_provenance.get('input_coordinate_space') == 'native_depth_pixels'
    for camera in cameras:
        view = camera['view']
        rgb_dir = output / 'videos/chunk-000' / ('observation.images.rgb.'+view.name)
        rgb_dir.mkdir(parents=True,exist_ok=True)
        depth_dir = output / 'videos/chunk-000' / ('observation.images.depth.'+view.name)
        if camera['depth_topic']:
            depth_dir.mkdir(parents=True,exist_ok=True)
        alignment = 'registered_to_rgb' if camera['depth_transform'] is not None else 'native_unregistered'
        if camera['depth_topic']:
            depth_sources[view.name] = {'frame_count': 0, 'total_count': 0, 'valid_count': 0,
                                        'empty_frame_count': 0, 'min_mm': None, 'max_mm': None}
        if pairs and pairs[0][1][camera['topic']].get('source_video_codec'):
            save_jsonl(output/'meta'/('video_source_'+view.name+'.jsonl'),
                [dict(frame_index=i,anchor_timestamp_ns=t,source_timestamp_ns=item['timestamp'],
                      log_timestamp_ns=item['log_time'],source_frame_id=item['message']['header']['frame_id'],
                      source_codec=item['source_video_codec'],topic=camera['topic'])
                 for i,(t,ms) in enumerate(pairs) for item in [ms[camera['topic']]]])
        for index, (_, matches) in enumerate(pairs):
            rgb_item=matches[camera['topic']]
            actual=rgb_item['message']['header']['frame_id'];expected=camera['frame']
            sequence_id=(rgb_item.get('source_video_codec') and camera['transform'] is None
                         and actual.isascii() and actual.isdecimal() and expected.isascii() and expected.isdecimal())
            if actual != expected and not sequence_id:
                raise ValueError('RGB frame_id changed within approved segment')
            (rgb_dir / f'episode_000000_{index}.jpg').write_bytes(jpeg(matches[camera['topic']]))
            if camera['depth_topic']:
                if camera['depth_info'] and matches[camera['depth_topic']]['message']['header']['frame_id'] != camera['depth_info']['frame_id']:
                    raise ValueError('depth frame_id disagrees with CameraInfo')
                depth = depth_array(matches[camera['depth_topic']])
                if camera['depth_info'] and depth.shape != (camera['depth_info']['height'],camera['depth_info']['width']):
                    raise ValueError('depth CameraInfo dimensions disagree with image')
                source_stats = depth_frame_stats(depth)
                source_quality = depth_sources[view.name]
                source_quality['frame_count'] += 1
                source_quality['total_count'] += source_stats['pixel_count']
                source_quality['valid_count'] += source_stats['valid_pixel_count']
                source_quality['empty_frame_count'] += int(source_stats['empty'])
                if not source_stats['empty']:
                    source_quality['min_mm'] = min(source_quality['min_mm'] or 65535, source_stats['min_valid_mm'])
                    source_quality['max_mm'] = max(source_quality['max_mm'] or 0, source_stats['max_valid_mm'])
                if camera['depth_transform'] is not None:
                    depth = register_depth_to_rgb(depth,camera['depth_info'],camera['info'],camera['depth_transform'])
                Image.fromarray(depth).save(depth_dir / f'episode_000000_{index}.png',format='PNG')
                depth_preview.write_frame(view.name, index, depth, source_stats=source_stats)
                # Resolve a reviewed RGB click against the exact retained
                # frame's registered depth and T_odom_camera pose.  Keep this
                # optional: sparse registration can leave a click without a
                # nearby measured pixel, and unknown camera TF must never be
                # replaced with an identity/guessed pose.
                if (not world_coordinate_done
                        and pixel_goal_provenance.get('status') == 'applied'
                        and pixel_goal_provenance.get('camera_view') == view.name
                        and pixel_goal_provenance.get('frame_index') == index):
                    try:
                        pose_key = 'pose.' + view.name
                        if camera['depth_transform'] is None:
                            raise ValueError('depth is native_unregistered; RGB pixel cannot map')
                        if pose_key not in rows[index] or camera['info'] is None:
                            raise ValueError('camera pose or intrinsics unavailable')
                        pixel_goal_provenance['world_coordinate'] = world_point_from_rgb_pixel(
                            depth, camera['info'], rows[index][pose_key],
                            pixel_goal_provenance['x'], pixel_goal_provenance['y'])
                        pixel_goal_provenance['world_coordinate_status'] = 'applied'
                    except ValueError as exc:
                        pixel_goal_provenance['world_coordinate_status'] = 'not_applied'
                        pixel_goal_provenance['world_coordinate_reason'] = str(exc)
                    world_coordinate_done = True
                feature = info['features']['observation.images.depth.'+view.name]
                shape = [int(depth.shape[0]),int(depth.shape[1]),1]
                if index and feature['shape'] != shape:
                    raise ValueError('depth dimensions changed within episode')
                feature['shape'] = shape
        tf_metadata = camera.get('tf_metadata') or {}
        pose_mode = camera.get('pose_mode') if camera['transform'] is not None else None
        camera_rows.append({'name':view.name,'width':view.width,'height':view.height,
            'fx':view.fx,'fy':view.fy,'cx':view.cx,'cy':view.cy,
            'camera_model':view.camera_model,'distortion_coefficients':list(view.distortion_coefficients),
            'intrinsics_available':camera['info'] is not None,'camera_info':camera['info'],
            'depth_camera_info':camera['depth_info'], 'rgb_topic':camera['topic'],'depth_topic':camera['depth_topic'],
            'render_rgb':True,'render_depth':bool(camera['depth_topic']), 'pose_available':camera['transform'] is not None,
            'pose_mode': pose_mode,
            'extrinsic':(None if pose_mode == 'dynamic_tf' else
                         (camera['transform'].tolist() if camera['transform'] is not None else None)),
            'height_m':float(camera['transform'][2,3]) if camera['transform'] is not None else None,
            'pitch_deg':None,
            'calibration_error':camera['calibration_error'],'depth_alignment':alignment,
            'T_rgb_depth':camera['depth_transform'].tolist() if camera['depth_transform'] is not None else None,
            'depth_unit':'millimeters', 'depth_invalid_value':0,
            'depth_projection': 'sparse_point_zbuffer_no_hole_filling' if alignment == 'registered_to_rgb' else 'native_depth_grid',
            'per_frame_extrinsics': 'meta/camera_poses.parquet' if pose_mode in {'dynamic_tf','static_tf'} else None,
            'extrinsic_source': ('recorded_dynamic_tf' if pose_mode == 'dynamic_tf' else
                                 'recorded_tf' if camera['transform'] is not None else
                                 'unresolved_recorded_tf'),
            'tf_path': tf_metadata.get('path') if pose_mode in {'dynamic_tf','static_tf'} else None,
            'tf_policy': ({'id': 'ex001_head_verified_v1' if ex001_head_policy else 'recorded_tf_strict_v1',
                           'decisions': tf_metadata.get('policy_decisions', [])}
                          if pose_mode in {'dynamic_tf','static_tf'} else None)})
    if (pixel_goal_provenance.get('status') == 'applied'
            and not world_coordinate_done):
        pixel_goal_provenance['world_coordinate_status'] = 'not_applied'
        pixel_goal_provenance['world_coordinate_reason'] = (
            'selected RGB frame has no exported depth stream')
    if (pixel_goal_provenance.get('status') == 'applied'
            and pixel_goal_provenance.get('world_coordinate_status') != 'applied'
            and 'pixel_goal_world_coordinate' not in missing):
        missing.append('pixel_goal_world_coordinate')
    if task == 'ObjectNav':
        from source_object_goal import recover_provenance, goal_xyz, legacy_worker_mode
        pixel_goal_provenance = recover_provenance(pixel_goal_provenance, session, annotation)
        xyz = goal_xyz(pixel_goal_provenance)
        info['navarena_extensions']['pixel_goal_provenance'] = pixel_goal_provenance
        info['navarena_extensions']['object_goal_status'] = 'ready' if xyz else 'requires_reannotation'
        if xyz:
            goal.update(goal_source='human_depth_click_recorded_odom_tf', nav_goal_source='reviewed_segment_endpoint_inferred')
            if not legacy_worker_mode():
                goal.update({f'goal_position_{a}': v for a, v in zip('xyz', xyz)})
                for row in rows:
                    row.update({f'goal_position_{a}': v for a, v in zip('xyz', xyz)})
                table = pa.Table.from_pylist(rows, schema=api._episode_schema(views))
                pq.write_table(table, data / 'episode_000000.parquet', compression='zstd')
                rows = table.to_pylist()
                stats = episode_stats(api, rows, cameras)
            if 'pixel_goal_world_coordinate' in missing: missing.remove('pixel_goal_world_coordinate')
        elif 'pixel_goal_world_coordinate' not in missing:
            missing.append('pixel_goal_world_coordinate')
    object_point = pixel_goal_provenance.get('world_coordinate')
    if pixel_goal_provenance.get('world_coordinate_status') == 'applied' and object_point:
        info['navarena_extensions']['object_points'] = {
            'path': 'meta/object_points.jsonl',
            'coordinate_frame': 'odom',
            'coordinate_unit': 'meters',
            'semantics': 'reviewed_object_point_backprojected_at_recorded_depth_time',
        }
    depth_preview_summary = depth_preview.finish()
    depth_quality = {'schema': 'internnav-depth-quality/1', 'unit': 'millimeters', 'invalid_value': 0,
                     'cameras': [], 'warnings': [],
                     'preview': {'manifest': 'qc/depth_preview/manifest.json',
                                 'viewer': 'qc/depth_preview/index.html', 'preview_only': True}}
    for exported in depth_preview_summary['cameras']:
        name = exported['name']
        source_quality = depth_sources[name]
        source_quality['valid_ratio'] = source_quality['valid_count'] / source_quality['total_count']
        # Coverage changes with the RGB grid size. Low coverage alone is not
        # missing depth; an entirely empty stream is an actual data problem.
        if exported['valid_count'] == 0:
            reason = 'source depth has no valid pixels' if source_quality['valid_count'] == 0 else 'depth registration produced no valid pixels'
            raise ValueError(f'{name}: {reason}; cannot publish an all-zero depth stream')
        if exported['empty_frame_count']:
            depth_quality['warnings'].append({'camera': name, 'empty_frame_count': exported['empty_frame_count']})
        depth_quality['cameras'].append({'name': name, 'source': source_quality, 'exported': exported})
    info['navarena_extensions']['depth_preview'] = dict(depth_quality['preview'])
    source_id = str(episode.get('episode_id') or session.name)
    episode_meta = {**episode, 'episode_id':source_id,'episode_index':0,'task_type':task.lower(),
        'split':'train','tasks':[episode['instruction']],'length':len(rows),'goal_source':'reviewed_segment_endpoint_inferred',
        'action_source':'odom_twist','rendered':False,'source_window_s':[args.start_seconds,args.end_seconds],
        'pixel_goal_provenance': pixel_goal_provenance,
        # ObjectNav keeps the reviewed point in the episode sidecar as an
        # explicit odom-frame metric coordinate.  It is derived from the
        # clicked RGB pixel, the same-frame registered depth and the recorded
        # camera pose; null means that this optional conversion was not
        # possible and is accompanied by a reason in pixel_goal_provenance.
        'object_world_coordinate': pixel_goal_provenance.get('world_coordinate'),
        **goal,**nav_goal,**readiness}
    if camera_pose_rows:
        matrix_type = pa.list_(pa.list_(pa.float64(), 4), 4)
        sidecar_schema = pa.schema([
            pa.field('episode_index', pa.int64()),
            pa.field('frame_index', pa.int64()),
            pa.field('camera', pa.string()),
            pa.field('timestamp_ns', pa.int64()),
            pa.field('base_pose', matrix_type),
            pa.field('extrinsic', matrix_type),
            pa.field('pose', matrix_type),
        ])
        pq.write_table(pa.Table.from_pylist(camera_pose_rows, schema=sidecar_schema),
                       meta / 'camera_poses.parquet', compression='zstd')
    if pixel_goal_provenance.get('world_coordinate_status') == 'applied' and object_point:
        save_jsonl(meta / 'object_points.jsonl', [{
            'episode_index': 0,
            'camera_view': pixel_goal_provenance.get('camera_view'),
            'camera_topic': pixel_goal_provenance.get('camera'),
            'frame_index': pixel_goal_provenance.get('frame_index'),
            'timestamp_s': pixel_goal_provenance.get('frame_timestamp_s'),
            'sample_id': pixel_goal_provenance.get('sample_id'),
            'bag_timestamp_ns': pixel_goal_provenance.get('bag_timestamp_ns'),
            'header_timestamp_ns': pixel_goal_provenance.get('header_timestamp_ns'),
            'click_pixel': object_point.get('click_pixel'),
            'depth_pixel': object_point.get('depth_pixel'),
            'depth_lookup': object_point.get('depth_lookup'),
            'depth_mm': object_point.get('depth_mm'),
            'camera_xyz_m': object_point.get('camera_xyz_m'),
            'world_xyz_m': object_point.get('world_xyz_m'),
            'coordinate_frame': 'odom',
            'coordinate_unit': 'meters',
            'pose_source': object_point.get('pose_source'),
            'depth_source': object_point.get('depth_source'),
        }])
    save_json(meta/'info.json',info)
    save_jsonl(meta/'odometry_alignment.jsonl', odometry_provenance)
    save_json(meta/'camera_config.json',{'schema_version':'1.0','coordinate_convention':{
        'pose':'T_odom_camera, camera optical +z forward +y down','base_pose':'ROS odom base_link pose',
        'extrinsic':'T_base_camera; null when unresolved','translation_unit':'meters'},'cameras':camera_rows,
        'omitted_image_topics':omitted_image_topics})
    from shared_tags import build_shared_metadata
    trajectory = shared_trajectory(odom_times, odom_states, zero, start, end)
    episode_meta.update(build_shared_metadata(episode_meta, verified_trajectory=trajectory))
    if episode_meta['shared_tags']['data_quality'] == 'discard':
        raise ValueError('Reviewed discard sample excluded from training publication')
    save_json(meta/'episode.json',episode_meta)
    save_jsonl(meta/'episodes.jsonl',[episode_meta])
    save_jsonl(meta/'tasks.jsonl',[{'task_index':0,'task':episode['instruction'], 'task_type':task,
        'manipulation_instruction':episode.get('manipulation_instruction','')}])
    save_jsonl(meta/'episodes_stats.jsonl',[stats])
    reference = {'episode_index':0,'episode_id':source_id,'reference_path':[
        row['observation.state'][:3]+[row['timestamp']] for row in rows],
        'reference_path_num_points':len(rows),'reference_path_length_m':path_length,
        'reference_path_planner':'none','reference_path_coordinate_frame':'odom','reference_path_source':'recorded_odom'}
    api._write_reference_paths_atomic(meta/'reference_paths.parquet',[reference])
    report = {'export_schema':SCHEMA,**readiness,'frame_count':len(rows),'quality':quality,
        'depth_quality': depth_quality,
        'omitted_image_topics':omitted_image_topics,
        'pixel_goal_provenance':pixel_goal_provenance,
        'missing_fields':missing,'decode_error_count':0,'image_warning_count':0,'elapsed_s':time.monotonic()-started,
        'source_files':signatures,'source_session':str(session),'source_robot_model':'EX001',
        'calibration_issues':{c['view'].name:c['calibration_error'] for c in cameras if c['calibration_error']}}
    if task == 'ObjectNav':
        report.update(object_goal_status='ready' if object_point else 'requires_reannotation',
                      object_goal_review_required=not bool(object_point), object_goal_repair_version='legacy-worker-pending-columns' if legacy_worker_mode() else 'exact-source-v1')
    for path, size, mtime in signatures:
        stat = Path(path).stat()
        if (stat.st_size,stat.st_mtime_ns)!=(size,mtime):
            raise ValueError('source changed during conversion')
    save_json(output/'qc/report.json',report)
    from internnav_validation import validate_export
    validate_export(output)
    print(json.dumps({'event':'internnav_conversion_complete','frames':len(rows),'path':str(output),
        'cameras':[view.name for view in views], 'missing_fields':missing,'quality':quality}),flush=True)
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--annotation-file',type=Path)
    parser.add_argument('--start-seconds',type=float,default=0)
    parser.add_argument('--end-seconds',type=float)
    parser.add_argument('--sample-hz',type=float,default=5)
    parser.add_argument('--max-frames',type=int,default=0)
    parser.add_argument('--all-images',action='store_true')
    parser.add_argument('--parquet',action='store_true')
    parser.add_argument('--min-duration-s',type=float,default=5)
    parser.add_argument('--min-path-length-m',type=float,default=1)
    parser.add_argument('--sync-tolerance-ms',type=float,default=100)
    args=parser.parse_args()
    numbers=[args.start_seconds,args.sample_hz,args.min_duration_s,args.min_path_length_m,args.sync_tolerance_ms]
    if args.end_seconds is not None:
        numbers.append(args.end_seconds)
    if not all(math.isfinite(x) for x in numbers) or args.sample_hz<=0 or args.start_seconds<0 or args.max_frames<0 or args.sync_tolerance_ms<=0 or min(args.min_duration_s,args.min_path_length_m)<0:
        parser.error('invalid finite conversion settings')
    try:
        convert(args)
    except Exception as exc:
        # The worker preserves failed staging and logs; never publish partials.
        print(f'conversion failed: {type(exc).__name__}: {exc}',flush=True)
        return 1
    return 0


if __name__=='__main__':
    raise SystemExit(main())
