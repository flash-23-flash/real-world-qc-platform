"use strict";

// Recorder UI only. No ROS publish calls; recording actions require a user click.
const byId = (id) => document.getElementById(id);
const el = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
};
const finite = (value) => typeof value === "number" && Number.isFinite(value) && value >= 0;
const bytes = (value) => {
  if (!finite(value)) return "—";
  if (value < 1000) return `${Math.round(value)} B`;
  const units = ["kB", "MB", "GB", "TB"];
  let size = value / 1000;
  let unit = 0;
  while (size >= 1000 && unit < units.length - 1) { size /= 1000; unit += 1; }
  return `${size.toFixed(size < 10 ? 2 : 1)} ${units[unit]}`;
};
const duration = (value) => {
  if (!finite(value)) return "—";
  const n = Math.floor(value);
  const parts = [Math.floor(n / 3600), Math.floor(n / 60) % 60, n % 60];
  return (parts[0] ? parts : parts.slice(1)).map((v) => String(v).padStart(2, "0")).join(":");
};
const localTime = (value) => {
  if (!value) return "时间未记录";
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? date.toLocaleString("zh-CN", {hour12: false}) : String(value);
};
const damagedInstruction = (value) => !!String(value || "").trim() && /^[?？\s\uFFFD]+$/.test(String(value));
const phaseText = {
  idle: "等待校验", verifying: "正在校验话题", verified: "校验通过", verify_failed: "校验未通过",
  starting: "正在启动录制", recording: "● 录制中", stopping: "正在安全关包", packing: "正在完成录包",
  awaiting_result: "已停录 · 等待任务结果", done: "录制已完成", aborted: "已放弃 · 本地保留",
  interrupted: "录制已中断", error: "需要检查",
};
const resultText = {success: "成功", failure: "失败", partial: "部分完成", unknown: "无法判定"};
const statusLabels = {
  local_only: ["DAgger 仅保存在本地 · 暂停自动回传", "amber"],
  idle: ["尚未开始", ""], recording: ["录制中 · 数据保存在本地", "green"],
  pending: ["等待回传", "amber"], queued: ["排队等待回传", "amber"],
  hashing: ["检查源文件 / 计算校验值", "blue"], deriving: ["旧流程：正在生成派生数据", "amber"],
  uploading: ["正在上传对象存储", "blue"], uploaded: ["对象存储已上传 · 平台 待核验", "blue"],
  awaiting_cpfs: ["等待 平台接收与完整校验", "blue"], verifying: ["平台 正在校验", "blue"],
  cpfs_verified: ["平台 已校验 · 等待清理源文件", "green"],
  cleaning: ["平台 已校验 · 正在清理源文件", "green"], cleaned: ["平台 已备份 · 本地大文件已清理", "green"],
  retry_wait: ["回传受阻 · 等待自动重试", "amber"], failed: ["回传未完成 · 本地保留", "red"],
  error: ["需要检查 · 本地保留", "red"], awaiting_result: ["等待填写任务结果", "amber"],
  interrupted: ["录制中断 · 本地保留", "amber"], aborted: ["已放弃 · 本地保留", "amber"],
  verified: ["话题已校验 · 等待开始录制", ""], verifying_topics: ["正在校验录制话题", ""],
  done: ["录制已结束 · 等待回传状态", "amber"], completed: ["录制已结束 · 等待回传状态", "amber"],
  starting: ["正在启动录制", ""], stopping: ["正在写入缓存并关闭录包，最多等待 5 分钟，请勿拔盘", "blue"],
};
const topicZh = {
  "/camera1/usb_cam1/image_raw/image_compressed": "左腕相机", "/camera3/usb_cam3/image_raw/image_compressed": "右腕相机",
  "/camera_head_front/color/image_raw/compressed": "头部前视相机", "/camera_head_front/depth/image_raw": "头部深度",
  "/left_arm/joint_states": "左臂关节", "/right_arm/joint_states": "右臂关节",
  "/left_arm/end_pose": "左臂末端位姿", "/right_arm/end_pose": "右臂末端位姿",
  "/left_gripper/joint_states": "左夹爪", "/right_gripper/joint_states": "右夹爪",
  "/head/joint_states": "头部关节", "/lift/joint_states": "升降关节", "/odom": "底盘里程计",
  "/tracked_pose": "地图定位", "/tf": "动态坐标变换", "/tf_static": "静态坐标变换",
  "/livox/lidar": "雷达点云", "/livox/imu": "雷达 IMU", "/chassis/cmd_vel": "底盘速度指令",
  "/left_arm_joint_controller/commands": "左臂关节指令", "/right_arm_joint_controller/commands": "右臂关节指令",
  "/left_gripper_controller/commands": "左夹爪指令", "/right_gripper_controller/commands": "右夹爪指令",
  "/lift_position_controller/commands": "升降指令", "/head_position_controller/commands": "头部指令",
  "/left_arm_cartesian_controller/pose_cmd": "左臂位姿指令", "/right_arm_cartesian_controller/pose_cmd": "右臂位姿指令",
};

let latestState = null;
let latestHistory = [];
let initialized = false;
let instructionDirty = false;
let lastRunId = null;
let postBusy = false;
let connected = false;
let statusTimer = null;
let historyTimer = null;
let polling = false;
let lastTopicSignature = "";
let lastHistorySignature = "";
let actionError = "";
let collectionPlan = null;
let planBusy = false;
let planRequest = 0;
let collectionInitialized = false;
let collectionWasLocked = false;
const collectionLocked = (s) => ["starting", "recording", "stopping", "packing", "awaiting_result"].includes(s?.phase);

function displayPlan(plan, instruction = "") {
  const dagger = byId("taskCategory").value === "dagger";
  byId("generatedTask").hidden = dagger;
  byId("daggerHint").hidden = !dagger;
  byId("daggerReasonField").hidden = !dagger;
  byId("daggerReason").required = dagger;
  byId("instruction").value = plan?.instruction || instruction;
  byId("taskPreparation").textContent = plan?.preparation || "";
  byId("taskDimensions").replaceChildren(...Object.values(plan?.dimensions || {}).map((value) => el("span", "task-chip", value)));
}

async function generateTask() {
  if (collectionLocked(latestState)) return;
  byId("daggerReason").value = "";
  const request = ++planRequest;
  const category = byId("taskCategory").value;
  if (category === "manipulation" && !byId("manipulationTask").value) byId("manipulationTask").value = "pick_trash";
  byId("manipulationField").hidden = category !== "manipulation";
  byId("regenerateTask").hidden = !(category === "navigation" || (category === "manipulation" && byId("manipulationTask").value === "take_snack"));
  planBusy = true;
  collectionPlan = null;
  displayPlan(null, "正在生成任务…");
  refreshActions();
  try {
    const result = await api("/api/task-plan", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({category, action: byId("manipulationTask").value})});
    if (request !== planRequest || collectionLocked(latestState)) return;
    collectionPlan = result.plan;
    displayPlan(collectionPlan);
    showActionError("");
  } catch (error) {
    if (request !== planRequest) return;
    displayPlan(null);
    showActionError(`任务生成失败，请重新选择任务类别重试：${error.message || error}`);
  } finally {
    if (request === planRequest) { planBusy = false; refreshActions(); }
  }
}

function renderCollection(s) {
  const locked = collectionLocked(s);
  if (locked) {
    ++planRequest; // A late preview response must not replace the recording task.
    planBusy = false;
    collectionPlan = s.collection_task || null;
    if (s.operator_name) byId("operatorName").value = s.operator_name;
    if (collectionPlan) {
      byId("taskCategory").value = collectionPlan.category;
      if (collectionPlan.category === "manipulation" && collectionPlan.action) byId("manipulationTask").value = collectionPlan.action;
      byId("daggerReason").value = collectionPlan.dagger_reason || "";
    }
    displayPlan(collectionPlan, s.instruction || "");
  } else if (!collectionInitialized || collectionWasLocked) {
    if (!collectionInitialized) {
      try { byId("operatorName").value = localStorage.getItem("vln-collection-operator") || ""; } catch (_) {}
    }
    generateTask();
  }
  byId("manipulationField").hidden = byId("taskCategory").value !== "manipulation";
  byId("regenerateTask").hidden = !(byId("taskCategory").value === "navigation" || (byId("taskCategory").value === "manipulation" && byId("manipulationTask").value === "take_snack"));
  collectionInitialized = true;
  collectionWasLocked = locked;
  byId("daggerReason").disabled = locked;
}
let selectedGroups = new Set();
const fallbackGroups = [
  ["nav_rgb", "导航 RGB", "头部、胸部、底盘图像"], ["nav_depth", "导航深度", "头部、底盘深度图"],
  ["calibration", "相机标定", "导航相机 CameraInfo"], ["base_localization", "定位与 TF", "odom、定位位姿、TF"],
  ["lidar_imu", "雷达与 IMU", "点云体积较大"], ["head_lift", "头部与升降", "相机动态几何相关状态"],
  ["nav_control", "导航控制与轨迹", "底盘速度和执行反馈"], ["task_metadata", "任务与事件", "指令、分段、接管"],
  ["wrist_rgb", "腕部 / 夹爪相机", "左右腕图像"], ["manipulation", "机械臂与夹爪", "反馈和控制"],
  ["other", "其他配置话题", "未自动分类的话题"]
];

function showMessage(id, text) {
  byId(id).textContent = text || "";
  byId(id).hidden = !text;
}
function showActionError(text) {
  actionError = text || "";
  showMessage("error", actionError);
}
function connectionState(ok) {
  connected = ok;
  byId("connection").className = `connection ${ok ? "connected" : "disconnected"}`;
  byId("connection").textContent = ok ? "录制服务已连接" : "连接中断 · 显示上次状态";
  refreshActions();
}

function transferInfo(row) {
  const info = row.return_status && typeof row.return_status === "object" ? {...row.return_status} : {};
  let state = info.state || info.status;
  if (row.cleaned === true || info.cleanup_complete === true) state = "cleaned";
  if (!state || state === "idle") {
    if (row.pending_result || row.recording_status === "awaiting_result") state = "awaiting_result";
    else if (row.recording_status === "recording") state = "recording";
    else if (row.local_ready) state = "queued";
    else state = row.recording_status || "idle";
  }
  if (row.error && !info.error) { info.error = row.error; if (!info.state && !info.status) state = "error"; }
  const label = statusLabels[state] || [`状态：${state}`, "amber"];
  return {info, state, label};
}

function progressNode(info, state, includeLabel = false) {
  const node = el("div", "transfer-progress");
  if (includeLabel) {
    const label = statusLabels[state] || [`状态：${state}`, "amber"];
    node.append(el("div", `state-label ${label[1]}`, label[0]));
  }
  let current;
  let verb;
  const total = info.total_bytes;
  if (state === "hashing") { current = info.hashed_bytes; verb = "源文件校验"; }
  else if (state === "uploading") { current = info.uploaded_bytes; verb = "已上传"; }
  else if (["awaiting_cpfs", "verifying"].includes(state) && finite(info.verified_bytes)) { current = info.verified_bytes; verb = "平台 已校验"; }
  if (finite(current) && finite(total) && total > 0) {
    const ratio = Math.min(1, current / total);
    const track = el("div", "progress-track");
    track.setAttribute("role", "progressbar");
    track.setAttribute("aria-label", verb);
    track.setAttribute("aria-valuemin", "0");
    track.setAttribute("aria-valuemax", "100");
    track.setAttribute("aria-valuenow", (ratio * 100).toFixed(1));
    const fill = el("span");
    fill.style.width = `${ratio * 100}%`;
    track.append(fill);
    const note = el("div", "progress-note");
    note.append(el("span", "", `${verb} ${bytes(current)} / ${bytes(total)}`), el("span", "", `${(ratio * 100).toFixed(1)}%`));
    node.append(track, note);
  } else if (state === "uploading" || state === "hashing") {
    node.append(el("div", "transfer-detail", "正在处理，等待字节进度；不按文件数量估算百分比。"));
  }
  if (["awaiting_cpfs", "uploaded"].includes(state)) node.append(el("div", "transfer-detail", "源文件继续保留，收到可信 平台 校验回执后才清理。"));
  if (state === "cleaned" && finite(info.deleted_bytes)) node.append(el("div", "transfer-detail", `已释放 ${bytes(info.deleted_bytes)} · 保留追溯信息 ${bytes(info.retained_bytes)}`));
  if (info.current_file && ["hashing", "uploading"].includes(state)) node.append(el("div", "transfer-detail", String(info.current_file)));
  if (info.retry_after_epoch && state === "retry_wait") node.append(el("div", "transfer-detail", `下次重试：${localTime(Number(info.retry_after_epoch) * 1000)}`));
  if (info.manual_review) node.append(el("div", "transfer-detail error-text", "安全校验未通过，需要人工检查；不会自动删除源文件。"));
  const message = info.error || info.error_code || info.note;
  if (message) node.append(el("div", `transfer-detail ${["error", "failed", "retry_wait"].includes(state) ? "error-text" : ""}`, message));
  if (info.cpfs_destination) node.append(el("div", "transfer-detail mono", `回传目标：${info.cpfs_destination}`));
  if (info.updated_at) node.append(el("div", "transfer-detail", `状态更新时间：${localTime(info.updated_at)}`));
  return node;
}

function renderDisk(disk = {}) {
  byId("diskFree").textContent = bytes(disk.available_bytes);
  byId("backlogBytes").textContent = bytes(disk.backlog_bytes);
  const reserve = finite(disk.reserve_bytes) ? disk.reserve_bytes : 20e9;
  const stop = finite(disk.stop_free_bytes) ? disk.stop_free_bytes : 22e9;
  const resume = finite(disk.resume_free_bytes) ? disk.resume_free_bytes : 25e9;
  byId("diskReserve").textContent = `预留 ${bytes(reserve)} · 至少 ${bytes(resume)} 可开始`;
  const backlogCap = !disk.disk_only && finite(disk.max_backlog_bytes) ? `本地未清理原始数据上限 ${bytes(disk.max_backlog_bytes)}。` : "";
  const backlogResume = !disk.disk_only && finite(disk.resume_backlog_bytes) ? `仅积压超限时，回传积压降至 ${bytes(disk.resume_backlog_bytes)} 以下且空间充足即可手动开始新录制。` : "";
  byId("protectionPolicy").textContent = `最低预留 ${bytes(reserve)}；可用空间至少 ${bytes(resume)} 才能开始。录制中接近 ${bytes(stop)} 或预测将触线时提前关包。${backlogCap}${backlogResume}原包仅在 平台 校验通过后自动清理。`;
  const ratio = finite(disk.total_bytes) && disk.total_bytes > 0 && finite(disk.available_bytes) ? Math.min(1, disk.available_bytes / disk.total_bytes) : 0;
  byId("diskFill").style.width = `${ratio * 100}%`;
  byId("diskFill").className = finite(disk.available_bytes) && disk.available_bytes <= reserve ? "danger" : (disk.blocked ? "warning" : "");
  let warning = "";
  if (disk.blocked) warning = `磁盘保护：${disk.blocked_reason || "空间不足或尚未完成安全回传，暂不能开始新的录制。"}`;
  else if (!finite(disk.available_bytes)) warning = "暂时无法读取磁盘余量，为安全起见禁止开始录制。";
  showMessage("diskAlert", warning);
}

function renderTopics(s) {
  const topics = Array.isArray(s.topics) ? s.topics.filter((row) => row.kind !== "meta") : [];
  const passed = topics.filter((row) => row.status === "ok").length;
  byId("topicSummary").textContent = `${passed} / ${topics.length} 个话题已收到`;
  const signature = JSON.stringify([s.phase === "verifying", topics]);
  if (signature === lastTopicSignature) return;
  lastTopicSignature = signature;
  const data = document.createDocumentFragment();
  const commands = document.createDocumentFragment();
  topics.forEach((topic) => {
    const statuses = {ok: ["已收到", "ok"], pending: [s.phase === "verifying" ? "校验中" : "未校验", "pending"], missing: ["不存在", "bad"], no_publisher: ["无发布", "bad"], timeout: ["超时", "warn"], error: ["错误", "bad"]};
    const [label, color] = statuses[topic.status] || [String(topic.status || "未知"), "pending"];
    const row = el("tr");
    row.append(el("td", "", topicZh[topic.topic] || topic.topic));
    const name = el("td"); name.append(el("code", "", topic.topic)); row.append(name);
    row.append(el("td", "", topic.type));
    const status = el("td"); status.append(el("span", `pill ${color}`, label)); row.append(status);
    row.append(el("td", "", topic.detail || ""));
    const command = topic.kind === "command" || /commands$|cmd_vel$|pose_cmd$|_controller\//.test(topic.topic || "");
    (command ? commands : data).append(row);
  });
  if (!topics.length) { const row = el("tr"); const cell = el("td", "muted", "尚未获得话题列表"); cell.colSpan = 5; row.append(cell); data.append(row); }
  byId("rowsData").replaceChildren(data);
  byId("rowsCmd").replaceChildren(commands);
}

function renderSelection(s) {
  const groups = Array.isArray(s.topic_groups) && s.topic_groups.length ? s.topic_groups : fallbackGroups.map(([id, label, description]) => ({id, label, description, default: id.startsWith("nav_")}));
  // New recordings default to every configured category, including wrist/
  // gripper cameras and manipulation. Operators can still deselect before
  // verification to control data volume.
  const current = Array.isArray(s.selection?.groups) ? s.selection.groups : groups.map(g => g.id);
  selectedGroups = new Set(current);
  const locked = ["starting", "recording", "stopping", "packing", "awaiting_result", "verifying"].includes(s.phase);
  const holder = byId("topicGroups");
  const signature = JSON.stringify([groups, current, locked]);
  if (holder.dataset.signature === signature) return;
  holder.dataset.signature = signature;
  holder.replaceChildren();
  for (const group of groups) {
    const label = el("label", `topic-group ${selectedGroups.has(group.id) ? "selected" : ""}`);
    const input = el("input"); input.type = "checkbox"; input.value = group.id; input.checked = selectedGroups.has(group.id); input.disabled = locked;
    input.addEventListener("change", () => { if (input.checked) selectedGroups.add(group.id); else selectedGroups.delete(group.id); label.classList.toggle("selected", input.checked); });
    const text = el("span"); text.append(el("b", "", group.label || group.id), el("small", "", group.description || ""));
    label.append(input, text); holder.append(label);
  }
  const seconds = Number(s.selection?.duration_seconds);
  if (Number.isFinite(seconds) && seconds >= 0 && document.activeElement !== byId("durationMinutes")) byId("durationMinutes").value = String(Math.round(seconds / 60));
  byId("selectionHint").textContent = locked ? "录制期间话题范围已锁定。" : `已选 ${selectedGroups.size} 类；选择机械臂/夹爪会显著增加数据量。`;
}

function refreshActions() {
  const s = latestState || {};
  const recording = s.phase === "recording";
  const awaiting = s.phase === "awaiting_result" || s.pending_result === true;
  const busy = ["verifying", "starting", "recording", "stopping", "packing", "awaiting_result"].includes(s.phase);
  byId("btnVerify").disabled = !connected || postBusy || busy;
  byId("applySelection").disabled = !connected || postBusy || busy;
  byId("btnStart").disabled = !connected || postBusy || planBusy || !collectionPlan || !byId("operatorName").value.trim() || (byId("taskCategory").value === "dagger" && !byId("daggerReason").value) || s.phase !== "verified" || !s.disk || !finite(s.disk.available_bytes) || s.disk.blocked === true;
  byId("btnStop").disabled = !connected || postBusy || (!recording && !awaiting);
  const locked = postBusy || ["starting", "recording", "stopping", "packing", "awaiting_result"].includes(s.phase);
  byId("instruction").readOnly = true;
  byId("operatorName").readOnly = locked;
  byId("taskCategory").disabled = locked;
  byId("daggerReason").disabled = locked;
  byId("manipulationTask").disabled = locked;
  byId("regenerateTask").disabled = locked || planBusy || !connected;
  byId("bagName").readOnly = locked;
  byId("taskResult").disabled = postBusy || ["starting", "stopping", "packing"].includes(s.phase);
  byId("resultReason").readOnly = byId("taskResult").disabled;
  byId("reasonRequirement").textContent = ["failure", "partial", "unknown"].includes(byId("taskResult").value) ? "此结果需填写说明" : "成功时可选";
  let hint = "请先校验相机、关节等观测话题，再开始录制。";
  if (!connected) hint = "服务连接中断，操作已禁用。当前显示的是上次读取的数据。";
  else if (awaiting) hint = "本段已安全停止；请补充任务结果，再点击完成录制进入回传。";
  else if (recording) hint = "正在持续录制全部配置话题。结束前选择任务结果，无需逐步打点。";
  else if (postBusy || ["starting", "stopping", "packing"].includes(s.phase)) hint = "正在处理，请等待服务完成；不要重复点击或关闭录制服务。";
  else if (s.disk && s.disk.blocked) hint = s.disk.blocked_reason || "等待安全回传与自动清理，磁盘保护恢复后才能开始。";
  else if (byId("taskCategory").value === "dagger" && !byId("daggerReason").value) hint = "请选择本次 DAgger 原因；完成话题校验后才能开始录制。";
  else if (s.phase === "verified") hint = "话题已通过校验。确认姓名和本次任务信息后，点击开始录制。";
  else if (s.phase === "done") hint = "本次已提交回传。下一次录制前请再次校验，可在下方查看历史进度。";
  byId("actionHint").textContent = hint;
}

function render(s) {
  latestState = s;
  const robotId = typeof s.robot_id === "string" && s.robot_id ? s.robot_id : "";
  byId("robotIdentity").textContent = robotId ? `机器人 ID · ${robotId}` : "机器人 ID · 服务未提供";
  document.title = robotId ? `${robotId} · 真机数采与回传` : "真机数采 · 录制与回传";
  const newRun = !!s.run_id && s.run_id !== lastRunId;
  if (newRun) {
    byId("taskResult").value = resultText[s.task_result] ? s.task_result : "";
    byId("resultReason").value = s.result_reason || "";
    lastRunId = s.run_id;
  }
  renderCollection(s);
  initialized = true;
  const instructionWarning = s.instruction_warning || (damagedInstruction(s.instruction) ? "原任务指令已是问号，无法还原。请重新填写中文任务，不会用示例代替真实任务。" : "");
  showMessage("instructionWarning", instructionWarning);
  byId("phase").textContent = phaseText[s.phase] || s.phase || "未知状态";
  byId("phase").className = `phase-pill ${s.phase === "recording" ? "recording" : (["awaiting_result", "verify_failed"].includes(s.phase) ? "warning" : (s.phase === "error" ? "error" : ""))}`;
  showMessage("error", s.error || actionError);
  byId("awaitingResult").hidden = !(s.phase === "awaiting_result" || s.pending_result === true);
  const record = s.recording && typeof s.recording === "object" ? s.recording : {};
  byId("recordBytes").textContent = bytes(record.bytes);
  byId("recordDuration").textContent = duration(record.duration_s);
  byId("recordRate").textContent = `写入速率 ${finite(record.rate_bytes_s) ? `${bytes(record.rate_bytes_s)}/s` : "—"}`;
  const active = s.phase === "recording" && record.active !== false;
  byId("recordingLive").textContent = active ? "实时更新" : (s.phase === "starting" ? "正在启动" : (s.phase === "stopping" ? "正在关包" : (s.run_id ? "本段已停止" : "尚未录制")));
  byId("recordingLive").className = `live-tag ${active ? "active" : ""}`;
  byId("recordByteHint").textContent = active ? "每秒更新 · 本段原始录包大小" : "按文件实际大小统计，不是内存占用";
  renderDisk(s.disk);
  const transfer = transferInfo({...s, recording_status: s.phase === "verifying" ? "verifying_topics" : s.phase});
  byId("returnStatus").textContent = transfer.label[0];
  byId("returnStatus").className = `return-summary ${transfer.label[1]}`;
  byId("currentProgress").replaceChildren(progressNode(transfer.info, transfer.state));
  const worker = s.return_worker || {};
  showMessage("workerWarning", worker.enabled === false ? "本页面未托管回传进程；请确认独立回传服务正在运行。" : (worker.enabled && worker.running === false ? "回传进程当前未运行，录制数据仍保留在机器人本地。" : ""));
  const meta = [];
  if (robotId) meta.push(`机器人 ID  ${robotId}`);
  if (s.output_root) meta.push(`存储根目录  ${s.output_root}`);
  if (s.run_id) meta.push(`录制 ID  ${s.run_id}`);
  if (s.started_at) meta.push(`开始时间  ${localTime(s.started_at)}`);
  if (s.bag_dir) meta.push(`本地路径  ${s.bag_dir}`);
  byId("meta").textContent = meta.join("\n");
  renderTopics(s);
  renderSelection(s);
  refreshActions();
}

function renderHistory(data) {
  const sessions = Array.isArray(data.sessions) ? data.sessions : [];
  latestHistory = sessions;
  byId("historyCount").textContent = String(sessions.length);
  const states = sessions.map(transferInfo);
  const cleaned = states.filter((item) => item.state === "cleaned").length;
  const waiting = states.filter((item) => !["cleaned", "idle"].includes(item.state)).length;
  byId("backlogCount").textContent = `${waiting} 条待处理 / 录制中 · ${cleaned} 条已清理`;
  const signature = JSON.stringify(sessions);
  if (signature !== lastHistorySignature) {
    lastHistorySignature = signature;
    const fragment = document.createDocumentFragment();
    for (const row of sessions) {
      const transfer = transferInfo(row);
      const card = el("article", "history-row");
      card.dataset.run = String(row.run_id || "");
      const info = el("div", "history-main");
      const instruction = damagedInstruction(row.instruction) ? "原始任务指令已损坏，无法还原" : (row.instruction || "未记录任务指令");
      info.append(el("div", "history-title", instruction), el("div", "history-id", row.run_id));
      const result = resultText[row.task_result] || (row.task_success === true ? "成功" : (row.task_success === false ? "失败" : "未标注"));
      const infoLine = el("div", "history-info");
      infoLine.append(el("span", "", localTime(row.started_at)), el("span", "", `任务结果：${result}`));
      info.append(infoLine);
      if (row.result_reason) info.append(el("div", "transfer-detail", `结果说明：${row.result_reason}`));
      const local = el("div", "history-local");
      local.append(el("div", "history-local-value", bytes(row.local_bytes)), el("div", "history-local-label", transfer.state === "cleaned" ? "仅保留追溯信息" : "机器人本地占用"));
      const progress = el("div", "history-progress");
      progress.append(progressNode(transfer.info, transfer.state, true));
      card.append(info, local, progress);
      fragment.append(card);
    }
    if (!sessions.length) fragment.append(el("div", "empty-state", "还没有历史录制。完成第一段录制后，回传进度会自动显示在这里。"));
    byId("historyRows").replaceChildren(fragment);
  }
  showMessage("historyError", "");
  byId("historyRefresh").textContent = `自动更新 · ${new Date().toLocaleTimeString("zh-CN", {hour12: false})}`;
}

async function api(path, opts = {}) {
  const control = new AbortController();
  const timeout = setTimeout(() => control.abort(), opts.method === "POST" ? 420000 : 8000);
  try {
    const response = await fetch(path, {...opts, cache: "no-store", signal: control.signal});
    const data = await response.json();
    if (!response.ok) {
      if (data.phase) render(data);
      throw new Error(data.error || `请求失败（HTTP ${response.status}）`);
    }
    return data;
  } finally { clearTimeout(timeout); }
}

async function action(path, payload) {
  if (postBusy || !connected) return;
  postBusy = true;
  showActionError("");
  refreshActions();
  try {
    const opts = {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload || {})};
    render(await api(path, opts));
  } catch (error) {
    showActionError(error.name === "AbortError" ? "请求等待超时，请先查看实时录制状态，勿重复操作。" : String(error.message || error));
  } finally {
    postBusy = false;
    refreshActions();
    if (polling) pollHistoryOnce();
  }
}

let historyPending = false;
async function pollHistoryOnce() {
  if (historyPending) return;
  historyPending = true;
  try { renderHistory(await api("/api/history")); }
  catch (error) { showMessage("historyError", "历史回传状态暂不可用，当前列表可能不是最新；不会据此判断备份完成。"); }
  finally { historyPending = false; }
}
async function statusLoop() {
  if (!polling) return;
  try { const s = await api("/api/status"); connectionState(true); render(s); }
  catch (error) { connectionState(false); }
  finally { if (polling) statusTimer = setTimeout(statusLoop, 1000); }
}
async function historyLoop() {
  if (!polling) return;
  await pollHistoryOnce();
  if (polling) historyTimer = setTimeout(historyLoop, 3000);
}
function poll(on) {
  polling = on;
  clearTimeout(statusTimer);
  clearTimeout(historyTimer);
  if (on) { statusLoop(); historyLoop(); }
}

byId("operatorName").addEventListener("input", () => {
  try { localStorage.setItem("vln-collection-operator", byId("operatorName").value.trim()); } catch (_) {}
  refreshActions();
});
byId("taskCategory").addEventListener("change", generateTask);
byId("daggerReason").addEventListener("change", () => { showActionError(""); refreshActions(); });
byId("manipulationTask").addEventListener("change", generateTask);
byId("regenerateTask").addEventListener("click", generateTask);
byId("taskResult").addEventListener("change", refreshActions);
byId("btnVerify").addEventListener("click", () => action("/api/verify"));
byId("applySelection").addEventListener("click", () => {
  const minutes = Number(byId("durationMinutes").value);
  if (!Number.isFinite(minutes) || minutes < 0 || minutes > 1440) { showActionError("定时分钟数须为 0–1440。"); return; }
  if (!selectedGroups.size) { showActionError("至少选择一个话题分类。"); return; }
  action("/api/selection", {groups: [...selectedGroups], duration_seconds: Math.round(minutes * 60)});
});
byId("btnStart").addEventListener("click", () => {
  const operatorName = byId("operatorName").value.trim();
  if (!operatorName || !collectionPlan || planBusy) {
    showActionError("请填写操作人姓名并选择本次任务。");
    return;
  }
  const plan = {...collectionPlan};
  if (plan.category === "dagger") {
    if (!byId("daggerReason").value) {
      showActionError("请选择本次 DAgger 原因后再开始录制");
      byId("daggerReason").focus();
      return;
    }
    plan.dagger_reason = byId("daggerReason").value;
  }
  action("/api/record/start", {operator_name: operatorName, collection_task: plan});
});
byId("btnStop").addEventListener("click", () => {
  const taskResult = byId("taskResult").value;
  const reason = byId("resultReason").value.trim();
  if (!resultText[taskResult]) {
    showActionError("完成录制前，请先选择本次任务结果。");
    byId("taskResult").focus();
    return;
  }
  if (taskResult !== "success" && !reason) {
    showActionError("失败、部分完成或无法判定时，请填写结果说明。");
    byId("resultReason").focus();
    return;
  }
  action("/api/record/stop", {task_result: taskResult, result_reason: reason});
});
poll(true);
