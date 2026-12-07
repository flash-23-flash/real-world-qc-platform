"""Recover a clicked object point at its exact raw depth acquisition time.

Independent of export sampling; never assigns pixels to a different RGB frame.
"""
from pathlib import Path
import json
import os
import math
import numpy as np
from internnav_sensor import stamp_ns, raw_depth_mm, compressed_depth_mm, world_point_from_rgb_pixel
from internnav_tf import TemporalTFGraph


def resolve_point(session, raw):
    from mcap_to_internnav import messages, camera_info, interpolate_odom
    from internnav_upstream import upstream
    if not isinstance(raw, dict) or not raw.get('camera'):
        raise ValueError('annotation_has_no_pixel_goal')
    if raw.get('coordinate_space') != 'native_depth_pixels':
        raise ValueError('source_recovery_requires_native_depth_annotation')
    topic = str(raw['camera'])
    bag = int(raw['bag_timestamp_ns']); header = int(raw['header_timestamp_ns'])
    x, y = float(raw['x']), float(raw['y'])
    if not all(math.isfinite(v) for v in (x, y)):
        raise ValueError('nonfinite_depth_pixel')
    files = sorted((Path(session)/'raw/bag').glob('*.mcap'))
    if not files: raise ValueError('source_mcap_unavailable')
    matches = [(typ, m, d) for _, typ, m, d in messages(files, [topic], bag-513, bag+514)
               if abs(m.log_time-bag) <= 512 and abs(stamp_ns(d,m.log_time)-header) <= 512]
    if len(matches) != 1: raise ValueError('clicked_source_frame_missing_or_ambiguous')
    typ, message, decoded = matches[0]
    frame = str(decoded.header.frame_id).lstrip('/')
    if raw.get('frame_id') and str(raw['frame_id']).lstrip('/') != frame:
        raise ValueError('clicked_source_frame_id_mismatch')
    stamp = stamp_ns(decoded, message.log_time)
    depth = raw_depth_mm(decoded) if typ == 'sensor_msgs/msg/Image' else compressed_depth_mm(decoded)
    if depth.shape != (raw.get('image_height'),raw.get('image_width')):
        raise ValueError('clicked_source_dimensions_mismatch')
    # Validate exact depth before loading TF/odom. Do not choose a nearby object.
    xi, yi = int(round(x)), int(round(y))
    if not (0 <= xi < depth.shape[1] and 0 <= yi < depth.shape[0]):
        raise ValueError('clicked_source_pixel_out_of_bounds')
    if depth[yi,xi] <= 0: raise ValueError('clicked_source_pixel_has_no_valid_depth')
    info_topic = topic.split('/depth/',1)[0]+'/depth/camera_info'
    robot=str(json.loads((Path(session)/'episode.json').read_text(encoding='utf-8-sig')).get('robot_id') or '').lower()
    policy='ex001' in robot or robot in {'381','machine381','431','machine431','613','machine613'}
    graph = TemporalTFGraph(ex001_head_policy=policy)
    for _, _, m, d in messages(files, ['/tf_static']): graph.add_static(d)
    infos, states, frames = [], {}, set()
    for t, _, m, d in messages(files, [info_topic,'/tf','/odom'], bag-1_000_000_000,bag+1_000_000_000):
        if t == '/tf': graph.add_dynamic(d,m.log_time)
        elif t == info_topic: infos.append(camera_info(d))
        else:
            pose, twist = d.pose.pose,d.twist.twist
            q=np.array([pose.orientation.x,pose.orientation.y,pose.orientation.z,pose.orientation.w])
            if not np.isfinite(q).all() or abs(np.linalg.norm(q)-1)>0.01:
                raise ValueError('invalid_source_odom_quaternion')
            q=q/np.linalg.norm(q)
            value=np.array([pose.position.x,pose.position.y,pose.position.z,*q,twist.linear.x,twist.angular.z])
            ts=stamp_ns(d,m.log_time)
            if ts in states and not np.allclose(states[ts],value,atol=1e-8):
                raise ValueError('conflicting_source_odom')
            states[ts]=value
            frames.add((str(d.header.frame_id).lstrip('/'),str(d.child_frame_id).lstrip('/')))
    if not infos or any(i!=infos[0] for i in infos):
        raise ValueError('source_depth_calibration_missing_or_changed')
    if infos[0]['frame_id'].lstrip('/') != frame:
        raise ValueError('source_depth_calibration_frame_mismatch')
    if len(frames)!=1 or next(iter(frames))[0]!='odom' or len(states)<2:
        raise ValueError('source_odom_missing_or_inconsistent')
    times=sorted(states); state=interpolate_odom(times,np.asarray([states[t] for t in times]),stamp,60_000_000)
    if state is None or not np.isfinite(state).all(): raise ValueError('source_odom_outside_tolerance')
    graph.finalize();base=next(iter(frames))[1]
    ext=graph.resolve(base,frame,stamp,60_000_000)
    names=['position_x','position_y','position_z','rotation_qx','rotation_qy','rotation_qz','rotation_qw','linear_velocity','angular_velocity']
    pose=np.asarray(upstream()._base_pose_matrix(dict(zip(names,state.tolist()))))@ext
    point=world_point_from_rgb_pixel(depth,infos[0],pose,x,y,max_radius=0)
    point.update(depth_source='exact_source_depth_uint16_millimeters',pose_source='recorded_odom_and_tf_at_clicked_depth_timestamp',
                 camera_frame=frame,source_topic=topic,source_bag_timestamp_ns=int(message.log_time),source_header_timestamp_ns=stamp,
                 source_pose=pose.tolist(),source_intrinsics=infos[0],tf_provenance=graph.chain_metadata(base,frame),
                 source_frame_retained_required=False)
    return point


def recover_provenance(provenance, session, annotation):
    result=dict(provenance or {})
    if result.get('world_coordinate_status')=='applied' and result.get('world_coordinate'):
        return result
    raw=(annotation.get('qc_annotation') or {}).get('pixel_goal') or result.get('input_pixel_goal')
    try:
        segment=annotation.get('qc_annotation') or {}
        markers=segment.get('markers') or {}
        start=segment.get('nav_start',markers.get('Nav_Start'))
        stop=segment.get('nav_stop',markers.get('Nav_Stop'))
        if raw and start is not None and stop is not None and not float(start)-1e-6 <= float(raw.get('timestamp_s',-1)) <= float(stop)+1e-6:
            raise ValueError('click_outside_approved_segment')
        point=resolve_point(session,raw)
        result.update(world_coordinate_status='applied',world_coordinate=point,world_coordinate_method='exact_source_depth_v1')
        result.pop('world_coordinate_reason',None)
    except (ValueError,KeyError,TypeError,OSError) as exc:
        result.update(world_coordinate_status='not_applied',world_coordinate_reason=str(exc),world_coordinate_method='exact_source_depth_v1')
    result['object_goal_review_required']=result.get('world_coordinate_status')!='applied'
    return result


def goal_xyz(provenance):
    world=(provenance or {}).get('world_coordinate') or {}
    if provenance.get('world_coordinate_status')!='applied': return None
    xyz=world.get('world_xyz_m')
    if (world.get('coordinate_frame')!='odom' or world.get('coordinate_unit')!='meters'
            or not isinstance(xyz,list) or len(xyz)!=3 or not all(isinstance(v,(int,float)) and math.isfinite(v) for v in xyz)):
        raise ValueError('invalid_object_world_coordinate')
    return xyz


def validate_goal_position(row, episode):
    coords=[row.get('goal_position_'+a) for a in 'xyz']
    if all(v is None for v in coords): return  # Legacy nullable exports remain readable.
    xyz=goal_xyz(episode.get('pixel_goal_provenance') or {})
    if xyz is None or any(v is None for v in coords) or not np.allclose(coords,xyz,atol=1e-8,rtol=0):
        raise ValueError('ObjectNav goal coordinates lack matching recorded-depth provenance')


def legacy_worker_mode():
    """Keep the already-running worker's cached old validator compatible.

    Only that exact parent process uses nullable Parquet goals; its published
    output is caught up after it exits. Every new worker writes numeric goals.
    """
    try:
        config=json.loads(Path(__file__).with_name('legacy_goal_worker.json').read_text())
        pid=os.getppid()
        return pid==config['pid'] and Path('/proc',str(pid),'stat').read_text().split()[21]==config['start_ticks']
    except (OSError,ValueError,KeyError,IndexError):
        return False
