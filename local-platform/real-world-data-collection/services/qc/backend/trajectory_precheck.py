"""Check the complete recording before a reviewer spends time segmenting it."""
import math
from recording_interval import recording_window, window_note
from real_trajectory_tags import clip_segment, diagnose_segment, coverage_info, BOUNDARY_TOLERANCE_S, MAX_BOUNDARY_MISSING_RATIO


def check_engine(engine):
    duration = engine.duration
    if not math.isfinite(duration) or duration <= 0:
        return {'status':'unavailable','scope':'full_recording','reason':'录制时长无效，无法形成完整轨迹。','diagnostics':[{'code':'invalid_duration'}]}
    window = recording_window(engine, 0., duration)
    start, stop = window['check_start'], window['check_stop']
    topics = [t for t in engine.info()['topics'] if t.get('message_count', 1)>0 and t['kind']=='pose' and t['topic'].rstrip('/').split('/')[-1] in {'odom','tracked_pose'}]
    topics.sort(key=lambda t:(not t['topic'].endswith('/odom'),t['topic']))
    details=[];read_failed=False
    # Preserve the existing continuity thresholds; never mistake coarse sampling
    # of an exceptionally long recording for an observed source-data gap.
    limit=2000 if duration<3000 else 4000
    if duration>=6000:
        return {'status':'read_error','scope':'full_recording','reason':'录制过长，当前采样精度不足以完成整条轨迹检查，请联系管理员；尚未判定数据有问题。'}
    for topic in topics:
        try:
            data=engine.trajectory(topic['id'],limit)
        except Exception:
            read_failed=True;continue
        if data.get('decode_errors'):
            read_failed=True;continue
        invalid=any(not all(isinstance(p.get(k),(int,float)) and math.isfinite(p[k]) for k in ('t','x','y')) for g in data.get('groups',[]) for p in g.get('points',[]))
        if invalid:
            details.append({'code':'invalid_coordinate','topic':topic['topic'],'reason':'轨迹包含无效的时间或坐标数值。'});continue
        try:
            points,frame=clip_segment(data.get('groups',[]),start,stop)
        except ValueError:
            detail=dict(diagnose_segment(data,start,stop),topic=topic['topic'])
            if detail['code']=='pose_gap':
                gap=max(detail['gaps'],key=lambda g:g['seconds'])
                detail['reason']=f"整条录制的位姿在 {gap['start']:.2f}–{gap['stop']:.2f} 秒断档，连续缺失 {gap['seconds']:.2f} 秒。"
            elif detail['code']=='pose_coverage':
                detail['reason']='整条录制检查：'+detail['reason']
            else:
                detail['reason']='整条录制存在位姿坐标系缺失、明显跳变或覆盖不足，轨迹检查未通过。'
            details.append(detail);continue
        coverage=coverage_info(start,stop,points[0]['time'],points[-1]['time'])
        return {'status':'ready','scope':'full_recording','duration_s':duration,
                'reason':window_note(window)+(f"轨迹检查通过：首尾少量缺失已容许（前 {coverage['leading_missing_s']:.2f} 秒、后 {coverage['trailing_missing_s']:.2f} 秒），按有效轨迹计算；请继续人工质检。" if coverage['boundary_trimmed'] else '整条轨迹检查正常，可以开始分段标注。'),
                'recording_window':window,
                'source':{'topic':topic['topic'],'frame':frame,'start':points[0]['time'],'stop':points[-1]['time'],**coverage,'sampled':data.get('sampled',False)},
                'checks':{'max_gap_s':2.5,'max_speed_m_s':5,'boundary_tolerance_s':BOUNDARY_TOLERANCE_S,'max_boundary_missing_ratio':MAX_BOUNDARY_MISSING_RATIO,'points':len(points)}}
    if read_failed:
        return {'status':'read_error','scope':'full_recording','reason':'整条轨迹尚未读完整，请重试；不能将读取失败直接判为质检不通过。'}
    if not details:
        details=[{'code':'missing_pose','reason':'整条录制没有可用的 odom / tracked_pose 位姿。'}]
    return {'status':'unavailable','scope':'full_recording','duration_s':duration,'recording_window':window,'reason':window_note(window)+details[0]['reason'],'diagnostics':details}


def compute_whole(sid, _start, _stop):
    from trajectory_jobs import CompactEngine
    return check_engine(CompactEngine(sid))
