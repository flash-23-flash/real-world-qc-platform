"""Bounded TF log-time reordering; never sort timestamps to hide regressions."""

POLICY_VERSION = 'tf-log-reorder-1ms-v1-20261118'
TF_REORDER_TOLERANCE_NS = 1_000_000
PHYSICAL_ORDER = 'file_id,chunk_offset,record_offset,id'


def tf_tolerance_ns(topic):
    # Dynamic TF only. Other streams and static TF retain strict ordering.
    return (TF_REORDER_TOLERANCE_NS
            if topic.get('type') == 'tf2_msgs/msg/TFMessage'
            and topic.get('topic', '').rstrip('/').split('/')[-1] == 'tf'
            else 0)


def count_sequence(groups, tolerance_ns):
    values = dict(nonmonotonic=0, duplicate=0, tolerated_reorders=0,
                  out_of_tolerance=0, max_lateness_ns=0, checked_messages=0)
    for group in groups:
        previous = high = None
        for current in group:
            current = int(current)
            values['checked_messages'] += 1
            if previous is not None:
                values['nonmonotonic'] += int(current < previous)
                values['duplicate'] += int(current == previous)
                late = max(0, high-current)
                values['max_lateness_ns'] = max(values['max_lateness_ns'], late)
                if late:
                    # Compare to the highest timestamp already observed, not
                    # just the previous message: many tiny backsteps must not
                    # allow an arbitrarily large cumulative clock regression.
                    field = 'tolerated_reorders' if late <= tolerance_ns else 'out_of_tolerance'
                    values[field] += 1
            high = current if high is None else max(high, current)
            previous = current
    return values


def timestamp_check(db, topic, mode, total):
    tid = topic['id'];tolerance = tf_tolerance_ns(topic)
    if mode == 'full' or total <= 512:
        rows = db.execute('SELECT t_ns FROM messages WHERE topic_id=? ORDER BY '+PHYSICAL_ORDER, (tid,))
        groups = [(row[0] for row in rows)]
    else:
        first = [r[0] for r in db.execute('SELECT t_ns FROM messages WHERE topic_id=? ORDER BY '+PHYSICAL_ORDER+' LIMIT 256', (tid,))]
        groups = [first]
        if total > len(first):
            # Reverse the tail back into physical order before comparing.
            descending = ','.join(field+' DESC' for field in PHYSICAL_ORDER.split(','))
            tail = [r[0] for r in db.execute('SELECT t_ns FROM messages WHERE topic_id=? ORDER BY '+descending+' LIMIT 256', (tid,))]
            groups.append(list(reversed(tail)))
    counts = count_sequence(groups, tolerance)
    status = ('fail' if counts['out_of_tolerance'] else
              'needs_review' if counts['duplicate'] else 'pass')
    max_ms = counts['max_lateness_ns']/1_000_000
    topic_name = topic.get('topic', '')
    if counts['out_of_tolerance']:
        message = (f"{topic_name}: {counts['out_of_tolerance']} timestamp(s) exceed "
                   f"{tolerance/1_000_000:g} ms reorder tolerance; max lateness {max_ms:.6f} ms")
    elif counts['duplicate']:
        message = f"{topic_name}: {counts['duplicate']} duplicate timestamps require review"
    elif counts['tolerated_reorders']:
        message = (f"{topic_name}: {counts['tolerated_reorders']} small TF timestamp reorder(s) "
                   f"within {tolerance/1_000_000:g} ms; max lateness {max_ms:.6f} ms")
    else:
        message = f'{topic_name}: sequence monotonic'
    return dict(name='timestamp_sequence', status=status, message=message,
                topic=topic_name, sampled=mode!='full', timestamp_clock='bag_log_time',
                timestamp_order='physical_mcap_record_order', policy_version=POLICY_VERSION,
                tolerance_ns=tolerance, tolerance_ms=tolerance/1_000_000,
                max_backstep_ms=max_ms, **counts)
