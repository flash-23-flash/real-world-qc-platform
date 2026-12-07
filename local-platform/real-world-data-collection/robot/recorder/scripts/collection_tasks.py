"""Selectable recording tasks. Generates metadata only, never robot commands."""
from __future__ import annotations

import random

VERSION = 1
DAGGER_REASONS = {
    "imminent_collision": "即将碰撞",
    "heading_deviation": "偏航",
    "unreasonable_trajectory": "轨迹不合理（类似S型）",
    "collision_recovery": "脱困（已发生碰撞）",
}
DIMENSIONS = {
    "path_shape": ("直行", "L 弯", "U 弯", "多次转弯"),
    "space": ("走廊", "门口", "狭窄通道", "进入会议室", "离开会议室", "房间到房间", "客厅到房间", "房间到客厅"),
    "target_condition": ("目标在前方", "目标在侧方", "目标在后方", "近目标微调"),
    "initial_heading": ("正对行进方向", "侧对行进方向", "背对行进方向"),
    "environment": ("绕过椅子", "绕过垃圾桶", "绕过箱子", "行人经过", "静态障碍与行人经过"),
    "distance": ("0–5 m", "5–10 m", "10–20 m"),
}
ACTIONS = {
    "pick_trash": ("捡垃圾", "捡起现场指定的垃圾，并放入垃圾桶。"),
    "take_snack": ("拿零食", "拿取现场指定的零食。"),
}
SNACK_SCENARIOS = ("静态障碍", "手持物体", "动态行人", "复杂窄通道")
SNACK_OBSTACLES = ("工学椅", "普通四脚椅子", "箱子", "竖直透明水瓶", "平放透明水瓶",
                   "一包抽纸", "键盘", "垃圾桶", "零食", "纸杯", "半开玻璃门")
SNACK_ARMS = ("左臂", "右臂", "双臂")
SNACK_HELD_OBJECTS = ("衣服", "篮子", "垃圾桶", "书包", "箱子")


def snack_plan(raw):
    values = raw.get("dimensions")
    if not isinstance(values, dict) or values.get("scenario") not in SNACK_SCENARIOS:
        raise RuntimeError("拿零食采集条件不完整，请点击换一条重新生成")
    scenario = values["scenario"]
    options = {"scenario": SNACK_SCENARIOS}
    if scenario == "静态障碍":
        options["obstacle"] = SNACK_OBSTACLES
    elif scenario == "手持物体":
        options.update(arm=SNACK_ARMS, held_object=SNACK_HELD_OBJECTS)
    elif scenario == "复杂窄通道":
        options["obstacle"] = SNACK_OBSTACLES[:-1]
    if set(values) != set(options) or any(values[k] not in allowed for k, allowed in options.items()):
        raise RuntimeError("拿零食采集条件无效，请重新生成")
    base = "从零食架拿取现场指定的零食，配送到本次随机选定的工位，然后从工位返回零食架。"
    if scenario == "静态障碍":
        detail = f"途中绕过或通过现场布置的{values['obstacle']}，按最短可行路径行进。"
        preparation = f"在路线中布置{values['obstacle']}等静态障碍；根据现场设置不同高度的障碍物。"
    elif scenario == "手持物体":
        detail = f"在行进路段用{values['arm']}携带{values['held_object']}，完成配送后返回。"
        preparation = f"在 7 楼准备{values['held_object']}，确认{values['arm']}携带方式；取放零食时先安全放置携带物，避免与取放动作冲突。"
    elif scenario == "动态行人":
        detail = "途中遇到行人阻挡时安全避让，完成配送后返回。"
        preparation = "安排人员在路线中模拟动态行人阻挡，保持安全距离。"
    else:
        detail = f"途中通过以{values['obstacle']}等障碍物组成的复杂窄通道，完成配送后返回。"
        preparation = f"用{values['obstacle']}等多种障碍物布置 70cm 以下窄通道；先确认机器人实际可通行，无法安全通行时调整场景或换一条。"
    return {"version": VERSION, "category": "manipulation", "action": "take_snack",
            "label": "拿零食", "task_type": "MobileManipulation", "instruction": base + detail,
            "dimensions": dict(values), "preparation": "开始前从现场可用工位随机选定一个，并明确告知操作者。" + preparation + "结束前选择任务结果；条件不合适可换一条。"}


def operator_name(value):
    if not isinstance(value, str):
        raise RuntimeError("请填写操作人姓名")
    value = value.strip()
    if (not value or len(value) > 80 or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or "\ufffd" in value or not value.strip("?？ ")):
        raise RuntimeError("请填写有效的操作人姓名（1–80 字）")
    return value


def canonical_plan(raw, *, require_dagger_reason=False):
    """Rebuild the preview from enumerated choices; never trust supplied text."""
    if not isinstance(raw, dict) or raw.get("version") != VERSION:
        raise RuntimeError("请重新选择任务，生成本次任务指令")
    category = raw.get("category")
    if category == "dagger":
        reason = raw.get("dagger_reason", "")
        if not isinstance(reason, str) or (reason and reason not in DAGGER_REASONS):
            raise RuntimeError("请选择有效的 DAgger 原因")
        if require_dagger_reason and not reason:
            raise RuntimeError("请选择本次 DAgger 原因后再开始录制")
        return {"version": VERSION, "category": "dagger", "action": "dagger",
                "label": "DAgger", "task_type": "DAgger", "instruction": "",
                "dimensions": {}, "preparation": "",
                "dagger_reason": reason, "dagger_reason_label": DAGGER_REASONS.get(reason, "")}
    if category == "manipulation":
        action = raw.get("action")
        if not isinstance(action, str) or action not in ACTIONS:
            raise RuntimeError("请选择捡垃圾或拿零食")
        if action == "take_snack":
            return snack_plan(raw)
        label, instruction = ACTIONS[action]
        return {"version": VERSION, "category": category, "action": action,
                "label": label, "task_type": "MobileManipulation", "instruction": instruction,
                "dimensions": {}, "preparation": "开始前确认指定物体和操作区域，结束前选择任务结果。"}
    if category != "navigation":
        raise RuntimeError("请选择导航、操作或 DAgger")
    values = raw.get("dimensions")
    if not isinstance(values, dict) or set(values) != set(DIMENSIONS):
        raise RuntimeError("导航采集条件不完整，请重新生成")
    if any(values[k] not in options for k, options in DIMENSIONS.items()):
        raise RuntimeError("导航采集条件无效，请重新生成")
    # Short routes must not require artificial detours to fit a complex shape.
    if values["path_shape"] in ("U 弯", "多次转弯") and values["distance"] != "10–20 m":
        raise RuntimeError("U 弯及多次转弯请使用 10–20 m 路线")
    route = {"走廊": "沿走廊到达指定目标点", "门口": "通过门口到达指定目标点",
             "狭窄通道": "通过狭窄通道到达指定目标点", "进入会议室": "从会议室外进入会议室内的指定目标点",
             "离开会议室": "从会议室内离开，到达会议室外的指定目标点",
             "房间到房间": "从当前房间出发，经过连接通道，进入另一个指定房间并到达目标位置",
             "客厅到房间": "从客厅出发，进入指定房间并到达目标位置",
             "房间到客厅": "从当前房间出发，进入客厅并到达指定目标位置"}[values["space"]]
    avoidance = {"绕过椅子": "绕过路径中的椅子", "绕过垃圾桶": "绕过路径中的垃圾桶",
                 "绕过箱子": "绕过路径中的箱子", "行人经过": "避让经过的行人",
                 "静态障碍与行人经过": "绕过静态障碍并避让经过的行人"}[values["environment"]]
    instruction = f"{route}，途中{avoidance}，按最短可行路径行进，到达后停稳。"
    if values["target_condition"] == "近目标微调":
        instruction = instruction.replace("到达后停稳", "接近目标时微调位置和朝向，准确到达后停稳")
    preparation = (f"在雪花 7/8/9 楼的实际场景选取起终点：{values['path_shape']}、{values['space']}；"
                   f"{values['target_condition']}，初始朝向{values['initial_heading']}；"
                   f"可行路径长度 {values['distance']}。布置条件：{values['environment']}。"
                   "先向操作者明确目标点；路线形状由现场布局决定，不为凑路线绕远。条件不合适可换一条。")
    if values["space"] in ("房间到房间", "客厅到房间", "房间到客厅"):
        preparation += "本次跨房间任务须先明确实际起点房间、目标房间或客厅以及终点位置；房间到房间必须是两个不同房间。确认连接通道可通行，按现场实际距离选择条件，不为凑路径长度绕行。"
    return {"version": VERSION, "category": category, "action": "", "label": "纯导航",
            "task_type": "PointNav", "instruction": instruction, "dimensions": dict(values),
            "preparation": preparation}


def generate_plan(category, action=None, rng=None):
    rng = rng or random.SystemRandom()
    if category == "manipulation" and action == "take_snack":
        scenario = rng.choice(SNACK_SCENARIOS)
        values = {"scenario": scenario}
        if scenario == "静态障碍":
            values["obstacle"] = rng.choice(SNACK_OBSTACLES)
        elif scenario == "手持物体":
            values.update(arm=rng.choice(SNACK_ARMS), held_object=rng.choice(SNACK_HELD_OBJECTS))
        elif scenario == "复杂窄通道":
            values["obstacle"] = rng.choice(SNACK_OBSTACLES[:-1])
        return canonical_plan({"version": VERSION, "category": category, "action": action, "dimensions": values})
    if category == "navigation":
        values = {k: rng.choice(options) for k, options in DIMENSIONS.items()}
        if values["path_shape"] in ("U 弯", "多次转弯"):
            values["distance"] = "10–20 m"
        return canonical_plan({"version": VERSION, "category": category, "dimensions": values})
    return canonical_plan({"version": VERSION, "category": category, "action": action})
