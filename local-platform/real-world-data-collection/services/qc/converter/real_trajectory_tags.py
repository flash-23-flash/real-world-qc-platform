"""Adapt recorded robot poses to the unmodified NavArena coarse.v1 algorithm."""
import math
from recording_interval import recording_window, window_note
from navarena_coarse_tags import compute_episode_tags

BOUNDARY_POLICY_VERSION = "minor-boundary-v2-20261111"
BOUNDARY_TOLERANCE_S = 2.0
MAX_BOUNDARY_MISSING_RATIO = 0.05


def coverage_info(start, stop, first, last):
    duration = stop-start
    leading = max(0., first-start)
    trailing = max(0., stop-last)
    return {"policy_version": BOUNDARY_POLICY_VERSION,
            "requested_start": start, "requested_stop": stop,
            "effective_start": max(start, first), "effective_stop": min(stop, last),
            "leading_missing_s": leading, "trailing_missing_s": trailing,
            "coverage_ratio": max(0., 1.-(leading+trailing)/duration),
            "boundary_trimmed": leading+trailing > 1e-6,
            "boundary_tolerance_s": BOUNDARY_TOLERANCE_S,
            "max_boundary_missing_ratio": MAX_BOUNDARY_MISSING_RATIO}


def acceptable_boundary(start, stop, first, last):
    c = coverage_info(start, stop, first, last)
    return (c["effective_stop"] > c["effective_start"]
            and c["leading_missing_s"] <= BOUNDARY_TOLERANCE_S+1e-6
            and c["trailing_missing_s"] <= BOUNDARY_TOLERANCE_S+1e-6
            and c["coverage_ratio"] >= 1.-MAX_BOUNDARY_MISSING_RATIO-1e-9)


AUTO_TAG_KEYS = ("trajectory_length", "trajectory_type", "turning_level")


def clip_segment(groups, start, stop):
    if not all(math.isfinite(v) for v in (start, stop)) or start < 0 or stop <= start:
        raise ValueError("请先填写有效的任务起止时间")
    candidates = []
    for group in groups:
        if not group.get("frame_id"):
            continue
        raw = group.get("points", [])
        if any(not all(type(p.get(k)) in (int, float) and math.isfinite(p[k])
                       for k in ("t", "x", "y")) for p in raw):
            raise ValueError("轨迹包含无效时间或坐标，不能忽略后判定通过")
        points = sorted(raw, key=lambda p: p["t"])
        if len(points) < 2 or not acceptable_boundary(start, stop, points[0]["t"], points[-1]["t"]):
            continue
        trajectory, covered, valid = [], 0., True
        for a, b in zip(points, points[1:]):
            lo, hi = max(start, a["t"]), min(stop, b["t"])
            if hi <= lo:
                continue
            dt = b["t"] - a["t"]
            if dt <= 0 or dt > 2.5 or math.hypot(b["x"]-a["x"], b["y"]-a["y"])/dt > 5:
                valid = False
                break
            for t in (lo, hi):
                if trajectory and trajectory[-1]["time"] == t:
                    continue
                f = (t-a["t"])/dt
                trajectory.append({"time": t, "position": [
                    a["x"]+(b["x"]-a["x"])*f, a["y"]+(b["y"]-a["y"])*f, 0.]})
            covered += hi-lo
        if valid and covered > 0 and stop-start-covered <= (stop-start)*MAX_BOUNDARY_MISSING_RATIO+1e-6:
            candidates.append((trajectory, group["frame_id"]))
    if len(candidates) != 1:
        raise ValueError("位姿缺失、间断、坐标系不明确或明显跳变，暂不能自动判定")
    return candidates[0]


def diagnose_segment(data, start, stop):
    """Explain observed gaps without treating interpolated gaps as real motion."""
    if data.get('decode_errors'):
        return {'code':'decode_error','reason':'位姿读取失败，请稍后重试；未生成轨迹标签。'}
    groups=[g for g in data.get('groups',[]) if g.get('frame_id') and len(g.get('points',[]))>=2]
    for group in groups:
        points=sorted(group['points'],key=lambda p:p['t'])
        gaps=[{'start':a['t'],'stop':b['t'],'seconds':b['t']-a['t']}
              for a,b in zip(points,points[1:]) if b['t']-a['t']>2.5 and max(start,a['t'])<min(stop,b['t'])]
        if gaps:
            gap=max(gaps,key=lambda g:g['seconds'])
            return {'code':'pose_gap','gaps':gaps,'reason':f"所选任务段的位姿在 {gap['start']:.2f}–{gap['stop']:.2f} 秒断档（{gap['seconds']:.2f} 秒）。请核对回放并调整任务起止时间，或标记质检不通过；不能用缺失轨迹生成标签。"}
        if not acceptable_boundary(start, stop, points[0]['t'], points[-1]['t']):
            return {'code':'pose_coverage','reason':f"位姿仅覆盖 {points[0]['t']:.2f}–{points[-1]['t']:.2f} 秒，未覆盖所选任务段。请核对任务起止时间。"}
    return {'code':'invalid_pose','reason':'位姿坐标系缺失、明显跳变或覆盖不足；请核对任务段，无法使用的录制可标记质检不通过。'}

def automatic_tags(engine, start, stop):
    try:
        start, stop = float(start), float(stop)
    except (TypeError, ValueError):
        return {"status": "invalid_segment", "tags": {}, "reason": "请先填写有效的任务起止时间"}
    if not all(math.isfinite(v) for v in (start, stop)) or start < 0 or stop <= start:
        return {"status": "invalid_segment", "tags": {}, "reason": "请先填写有效的任务起止时间"}
    if stop > engine.duration + .001:
        raise ValueError("任务结束时间超过录制时长")
    window = recording_window(engine, start, stop)
    start, stop = window['check_start'], window['check_stop']
    if stop <= start:
        return {"status": "unavailable", "tags": {}, "recording_window": window,
                "reason": "所选任务段仅包含任务/静态元数据，没有实际采集数据，请调整任务起止时间。"}
    topics = [t for t in engine.info()["topics"] if t.get("message_count", 1) > 0 and t["kind"] == "pose"
              and t["topic"].rstrip("/").split("/")[-1] in {"odom", "tracked_pose"}]
    topics.sort(key=lambda t: (0 if t["topic"].endswith("/odom") else 1, t["topic"]))
    reasons = []
    for topic in topics:
        try:
            data = engine.trajectory(topic["id"], 2000)
            if data.get("decode_errors"):
                raise ValueError("位姿解码不完整，请重试或核查数据")
            trajectory, frame = clip_segment(data["groups"], start, stop)
            coverage = coverage_info(start, stop, trajectory[0]["time"], trajectory[-1]["time"])
            result = compute_episode_tags(trajectory)
            return {"status": "ready", "recording_window": window, "tags": {
                "trajectory_length": result.path_length_bucket,
                "trajectory_type": result.trajectory_type,
                "turning_level": result.turn_severity},
                "metrics": {k: v for k, v in result.metrics.items()
                            if k in {"path_length_m", "total_abs_turn_deg", "turn_event_count", "min_turn_radius_m"}},
                "source": {"algorithm": "NavArena coarse.v1", "topic": topic["topic"],
                           "frame": frame, "start": trajectory[0]["time"], "stop": trajectory[-1]["time"],
                           **coverage,
                           "sampled": data.get("sampled", False),
                           "scope": "recorded_task_segment_xy"},
                "warning": window_note(window)+(f"首尾少量缺失已容许；轨迹按有效区间 {trajectory[0]['time']:.2f}–{trajectory[-1]['time']:.2f} 秒计算，仍需人工质检。" if coverage["boundary_trimmed"] else ""),
                "borderline": [x for x in result.borderline if x != "narrow"]}
        except ValueError as exc:
            reasons.append(str(exc))
    return {"status": "unavailable", "tags": {}, "recording_window": window, "reason": window_note(window)+(reasons[0] if reasons else "没有可用的机器人 odom / tracked_pose 位姿")}
