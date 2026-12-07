"""Separate explicit metadata-only bag boundaries from recorded sensor time.

Times always remain on the original bag clock. Unknown topics are observations,
not metadata: their timing must constrain coverage as well. Never infer an
interval from the odometry alone, which could hide real missing odometry.
"""
import math

POLICY_VERSION = 'explicit-metadata-boundaries-v1-20261117'
METADATA_TYPES = {
    '/instruction_data': 'std_msgs/msg/String',
    '/diversity_data': 'std_msgs/msg/String',
    '/distribute_data': 'std_msgs/msg/String',
    '/take_over_data': 'std_msgs/msg/String',
    '/calibration/intrinsic': 'std_msgs/msg/String',
    '/calibration/extrinsic': 'std_msgs/msg/String',
    '/tf_static': 'tf2_msgs/msg/TFMessage',
}


def recording_window(engine, start, stop):
    """Intersect a requested interval with the union of all nonmetadata topics.

    Missing/invalid topic timing falls back to the original interval. Empty
    registered topics cannot establish timing. Both a populated robot pose
    topic and an independent sensor stream are required to recognize a prelude.
    """
    result = {'policy_version': POLICY_VERSION, 'requested_start': start,
              'requested_stop': stop, 'data_start': 0., 'data_stop': engine.duration,
              'check_start': start, 'check_stop': stop, 'metadata_prefix_s': 0.,
              'metadata_suffix_s': 0., 'metadata_trimmed': False,
              'excluded_metadata_topics': []}
    observations, metadata = [], []
    for topic in engine.info().get('topics', []):
        count = topic.get('message_count')
        if count == 0:
            continue
        if not isinstance(count, int) or count < 1:
            return result
        first, last = topic.get('first_t'), topic.get('last_t')
        if (any(type(v) not in (int, float) or not math.isfinite(v) for v in (first, last))
                or first < 0 or last < first or last > engine.duration + 1e-6):
            return result
        if METADATA_TYPES.get(topic.get('topic')) == topic.get('type') and topic.get('type'):
            metadata.append(topic)
        else:
            observations.append(topic)
    has_pose = any(t.get('kind') == 'pose' and t.get('topic', '').rsplit('/', 1)[-1]
                   in {'odom', 'tracked_pose'} for t in observations)
    has_sensor = any(t.get('kind') in {'image', 'depth', 'joints'}
                     or t.get('type') in {'sensor_msgs/msg/Imu', 'sensor_msgs/msg/LaserScan'}
                     for t in observations)
    if not metadata or not has_pose or not has_sensor:
        return result
    first = min(t['first_t'] for t in observations)
    last = max(t['last_t'] for t in observations)
    if last <= first:
        return result
    lo, hi = max(start, first), min(stop, last)
    result.update(data_start=first, data_stop=last, check_start=lo, check_stop=hi,
                  metadata_prefix_s=max(0., min(stop, first)-start),
                  metadata_suffix_s=max(0., stop-max(start, last)),
                  metadata_trimmed=lo > start + 1e-6 or hi < stop - 1e-6,
                  excluded_metadata_topics=sorted(t['topic'] for t in metadata))
    return result


def window_note(window):
    if not window['metadata_trimmed']:
        return ''
    return (f"已排除仅含任务/静态元数据的包头 {window['metadata_prefix_s']:.2f} 秒、"
            f"包尾 {window['metadata_suffix_s']:.2f} 秒；"
            f"按原始时间轴 {window['check_start']:.2f}–{window['check_stop']:.2f} 秒检查实际数据。")
