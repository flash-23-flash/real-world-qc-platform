# VLN 真机数据链路方案（录制 → MinIO → CPFS → 回放）

版本：v0.1｜适用机型：当前 EX001 / 7 号机导航采集链路

## 同事共享入口

统一使用与质检平台相同格式的服务器地址：**http://replay.example.invalid:43193/**；质检平台为 **http://qc.example.invalid:43194/**。回放映射入口沿用质检平台已配置的公司出口，免登录查看，不需要逐个登记同事 IP。服务器上的共享网关直接访问只读回放后端，不依赖个人电脑在线或本机 SSH 隧道。

运行 `powershell -NoProfile -ExecutionPolicy Bypass -File .\start_replay_share.ps1` 会检查服务器健康状态并输出这个共享地址。`-LocalLan` 显式启用临时局域网预览；旧的显式 `-ListenAddress`、`-Port`、`-SshHost` 参数仍按局域网模式处理。

`http://PRIVATE_NETWORK_HOST:18093/` 是个人电脑的 Wi-Fi 地址，临时入口和防火墙仅允许 `PRIVATE_NETWORK_HOST/16`，不适合作为跨网段或公司 VPN 的统一链接。服务器网关允许通过内网路由到达的 RFC1918 私网来源（`PRIVATE_NETWORK_HOST/8`、`PRIVATE_NETWORK_HOST/12`、`PRIVATE_NETWORK_HOST/16`），以及质检平台已配置的两个公司公网出口 `PUBLIC_EGRESS_IP`、`PUBLIC_EGRESS_IP`，并保留只读限制。其余公网来源仍被拒绝。

具备内网路由时也可使用 `http://PRIVATE_NETWORK_HOST:43193/`。如果共享链接无法访问，请先确认同一网络能访问质检平台；拒绝响应中的 `client_ip` 为实际 TCP 来源，便于定位公司出口差异。网关日志默认写入服务器本地 `/tmp/vln-replay-share-<UID>/`，避免 CPFS 日志读取异常影响诊断。最新运行目录及验证结果见 `replay_share_deployment_20261014.json`；`replay_share_deployment_20261008.json` 仅保留历史记录。

## 1. 先说结论

目前链路的方向应当是：机器人不直接写 CPFS，而是先把一次完整录制上传到 MinIO；CPFS 侧再通过同步服务拉取。现有桌面文件中，`minio_upload.py` 是 MinIO 上行工具，`sync_vln_recordings.py` 是 MinIO→CPFS 下行工具，两者之间缺少“录制结束后的自动封包、哈希校验、完成标记、失败重试和回放索引”。`recorder.zip` 里的 Web 录包程序已经有 ROS 话题校验、MCAP 录制和任务打点，但它的 `rec.conf` 偏移动操作/机械臂，不能原样用于 VLN 导航。

本目录提供一个导航专用的最小闭环实现：

```text
测试人员
   │ 浏览器（录制控制，不提供遥控）
   ▼
机器人 vln_record_server.py
   │ ros2 bag record -s mcap
   │ episode.json / events.jsonl / manifest.json
   ▼
机器人本地 session（断网仍保留）
   │ upload_session.py：重试、SHA256、最后写 _SUCCESS
   ▼
MinIO  s3://vln-test/vln-recordings/raw/<robot>/<date>/<session>/
   │ sync_cpfs_ready.py：只拉取带 _SUCCESS 的 session
   ▼
CPFS /opt/vln-data/.../vln-recordings
   │ 后处理生成 MP4、关键帧、trajectory.jsonl（可后续接入）
   ▼
只读 replay_server.py + 浏览器回放
```

关键原则是：上传不成功也不能删除机器人本地数据；CPFS 不显示半包；回放站不连接 `/chassis/cmd_vel`，不复用带遥控能力的实时调试页面。

## 2. 已有代码的核查结果

实际文件名是：

- `C:\Users\admin\Desktop\minio_upload.py`：MinIO SDK 上行，支持 file/folder，但没有重试、哈希、manifest 和完成标志。
- `C:\Users\admin\Desktop\sync_vln_recordings.py`：MinIO→CPFS 拉取，默认 `vln-test/vln-recordings` 到 `/opt/vln-data/open_data/vln-recordings`；不能拿它做机器人上行。
- `C:\Users\admin\Desktop\recorder.zip`：包含 Web 录包原型。其 `web_recorder.py` 可复用状态机和前端交互，但 `rec.conf` 主要是三路压缩 RGB、双臂、夹爪和控制器话题，缺少当前 VLN 所需的完整 RGB-D、CameraInfo、TF 和轨迹块。

现有导航录包脚本可参考 [run_teleop_record.sh](../../.tmp/dualvln_post_mr36.git/.tmp/mr43_work/deploy/internnav_client_realworld/optional_tools/run_teleop_record.sh)，但它有两个必须补齐的缺口：

1. 当前模型实际订阅头部压缩 RGB `/camera_head_front/color/image_raw/compressed`，旧脚本只录 raw 版本。
2. 当前执行链还需要 `/trajectory_chunk/odom_from_start_position`，只录 `/trajectory_chunk` 不能完整重放。

## 3. 录制 profile 和话题

`navigation_topics.tsv` 是本目录的导航 profile。每行格式为：`required/optional、topic、ROS 类型、用途`。核心必选数据包括：

| 数据 | 话题 | 类型/关键字段 | 用途 |
| --- | --- | --- | --- |
| 头部 RGB | `/camera_head_front/color/image_raw`、`.../compressed` | `Image` / `CompressedImage`；header、时间戳、frame_id、尺寸、编码、data | 原始归档和模型实际输入 |
| 头部 depth | `/camera_head_front/depth/image_raw` | `sensor_msgs/msg/Image` | 目标投影、局部几何和避障 |
| 底盘 RGB-D | `/camera_chassis_front/color/image_raw`、`.../depth/image_raw` | `Image` | System1 局部轨迹和安全 |
| CameraInfo | 三组 color/depth 的 `.../camera_info` | K/D/R/P、分辨率、畸变模型、ROI | 像素—空间投影和配准 |
| 运动状态 | `/odom` | `nav_msgs/msg/Odometry`：pose、twist、协方差、frame_id | 实际轨迹、速度和路径长度 |
| 地图定位 | `/tracked_pose` | `geometry_msgs/msg/PoseStamped`：pose、frame_id | map 坐标终点误差；现场无数据时标记缺失 |
| 坐标变换 | `/tf`、`/tf_static` | `TFMessage`：translation、rotation、child_frame_id | 动态相机、头部/升降外参 |
| 关节状态 | `/head/joint_states`、`/lift/joint_states`、`/joint_states` | `JointState`：name、position、velocity、effort | 重建可动相机外参 |
| 执行命令 | `/chassis/cmd_vel` | `Twist`：linear、angular | 实际下发控制 |
| 规划/执行轨迹 | `/trajectory_chunk`、`/trajectory_chunk/odom_from_start_position` | `std_msgs/msg/String`，内部 JSON 的 timestamp、chunk_id、poses | 区分计划、执行前缀和真实轨迹 |

安全和诊断建议作为 optional 话题记录：`/livox/lidar`、`/livox/imu`、`/localization/heart_beat`、`/localization/error_code`、`/local_nav/system_status`、`/local_nav/system_error`、`/local_nav/algorith_module_state`、`/local_nav/safety_nav_state`、`/local_nav/elbow_safety_info`。其中定位错误和导航错误的自定义消息类型在历史文档中存在差异，启动前必须用 `ros2 topic type/info` 现场确认，不能把 `UNKNOWN` 类型直接写进正式 schema。

当前 `tracked_pose`、Livox 和定位状态不应默认视为可用：历史记录曾出现 `/tracked_pose` 无 publisher，以及 `/livox/lidar` 发布 `PointCloud2`、定位节点却等待 Livox `CustomMsg` 的类型不匹配。验证页面会把这类情况显示成 optional missing/unknown，不阻塞保留原始录包，但 manifest 必须带 `quality_flags`。

## 4. 一次录制的目录协议

```text
<output>/<robot_id>/<YYYY-MM-DD>/<session_id>/
  episode.json              # 任务、设备、操作者、结果
  recording_command.json    # 实际录制 topic/type 列表
  events.jsonl              # start/stop/接管/急停/step 等结构化事件
  manifest.json             # 文件大小、SHA256、上传状态
  raw/bag/                  # MCAP rosbag2
  derived/                  # 后处理 MP4、关键帧、trajectory.jsonl
  LOCAL_READY               # 本地封包完成
  upload_status.json        # queued/uploaded/failed
  upload.log
```

`episode.json` 至少保存 `schema_version、episode_id、run_id、robot_id、task_type、task_id、instruction、goal、started_at、ended_at、task_success、termination_reason、failure_reason、quality_flags`。训练和评测应使用 `task_success`，不要把 `/api/navigate` 的接口处理成功当作任务成功。

## 5. 机器人端启动方式

先在机器人安装依赖：

```bash
python3 -m pip install minio
export MINIO_ENDPOINT=PRIVATE_NETWORK_HOST:9000
export MINIO_BUCKET=vln-test
export MINIO_PREFIX=vln-recordings
export MINIO_ACCESS_KEY='由现场密钥管理员提供'
export MINIO_SECRET_KEY='由现场密钥管理员提供'
export VLN_ROBOT_ID=ex001_robot7
export VLN_RECORD_UPLOAD=1
```

不要把 `MINIO_ACCESS_KEY` 或 `MINIO_SECRET_KEY` 提交到 Git。桌面旧同步脚本内存在默认账号密码，正式部署应删除硬编码并改为环境变量或 secret store。

启动录制服务：

```bash
bash start_robot_recorder.sh
```

测试人员打开 `http://<机器人IP>:8080/recorder.html`，按以下顺序操作：

1. 填写 PointNav/ObjectNav、任务 ID、自然语言指令和目标 JSON。
2. 点击“检查 ROS 话题”；必选话题缺失时不要开始正式采集。
3. 点击“开始录制”，再启动或运行导航客户端。
4. 运行结束后点击“停止并生成 manifest”，系统发送 SIGINT 正常关闭 MCAP，随后异步上传。

机器人断网时，网页仍会显示本地 `done`，但 `upload_status` 会保持 `queued/failed`；可在网络恢复后手动重新执行：

```bash
python3 upload_session.py --session /home/robot/internnav_vln_recordings/ex001_robot7/2026-09-18/<session_id>
```

如果机器人账号只有对象写权限、没有 `ListBucket`/`DeleteObject`，使用最小画面上传器。它不调用 `bucket_exists`、列举或删除接口，只上传 `episode.json`、`derived/head_rgb.mp4`、`manifest.json`，最后写 `_SUCCESS`：

```bash
/home/robot/flash/.venv/bin/python upload_screen_minimal.py \
  --session /home/robot/logs/flash_recordings/ex001_robot7/2026-09-18/<session_id>
```

CPFS 端仍需使用另一组具备 `ListBucket` 和 `GetObject` 权限的同步凭据；没有 `_SUCCESS` 的半包不会被发布。最小模式只用于画面回放，不包含 MCAP、深度、轨迹或 JSONL 派生文件。

建议保留测试人员的客户端日志和调试审计文件，例如 `/home/robot/logs/internnav_client_v2/` 下的 navigate JSONL、模型输出、实际执行误差和 keyboard takeover 事件，并在停止时复制到 `derived/` 或 `events.jsonl`。这些不是 ROS 话题，不能只依赖 bag 自动生成。

## 6. CPFS 侧同步和回放

CPFS 机器上设置同一组 MinIO 环境变量后运行：

```bash
export VLN_RECORDINGS_DEST=/opt/vln-data/open_data/vln-recordings
bash run_cpfs_sync.sh
```

`sync_cpfs_ready.py` 只查找远端最后写入的 `_SUCCESS`；下载时先写 `.part`，下载完成后再原子替换，并按 `manifest.json` 的 SHA256/大小校验。校验通过后才写本地 `CPFS_READY`，默认还会调用 `derive_session.py` 生成 `derived/frames.jsonl`、`trajectory.jsonl` 和可播放的 RGB MP4（若 CPFS 节点安装了 ROS2 Python、OpenCV 和 cv_bridge）。这样回放页面不会看到半个 bag。

启动只读回放页面：

```bash
bash start_replay_server.sh
```

默认访问 `http://127.0.0.1:8093/`。如果需要远程查看，建议通过 SSH 隧道或带认证的反向代理暴露 8093；不要把现有 8092 实时调试页面直接暴露到数据平台，因为它包含启动任务、停止任务和底盘控制接口。当前 demo 页面已支持 session 列表、PointNav/ObjectNav 元数据、成功/失败、终止原因、事件 JSONL、视频文件和原始文件下载；后续可增加 MCAP 离线派生的低码率 MP4、轨迹 SVG、时间滑块和 RGB-D 同步播放。

## 7. PointNav / ObjectNav 旁车字段

PointNav 每次任务需要保存：起点 `start_pose`、目标 `goal_pose/goal_frame/goal_tolerance`、是否提供参考路径、参考路径来源和长度、专家/模型动作、实际终点、停止来源、碰撞/接管/超时。离线从 `odom + TF + CameraInfo + depth` 生成当前训练 loader 使用的 `goal.<camera>`、`pixel_traj.<camera>`、`relative_goal_frame_id.<camera>`、`local_point_goal.<camera>` 和 `final_point_goal.<camera>`。

ObjectNav 需要额外保存：`goal_category、goal_mode、ontology_version、goal_object_id、acceptable_instance_ids、goal_position、visibility(first_seen/visible/occluded/out_of_view/unknown)、bbox/mask（可选）、valid_stop_region、success_evidence_frame`。物体投影点和机器人可到达停止区域必须分开；当前 loader 只消费类别、单个 xyz、`object_goal` 和 waypoint，其余字段先放 `annotations/`，由独立评测器使用。

## 8. 验收标准

- 录制前必选 topic 有 live sample；实际模型头部输入和正式执行轨迹 topic 均在 bag 中。
- 每个 session 有唯一 `episode_id/run_id`，原始 MCAP、任务元数据、事件和配置可追溯。
- 上传采用“文件 → manifest → `_SUCCESS`”顺序；任意失败可重试，不覆盖其他 session。
- CPFS 只展示哈希校验通过的 `CPFS_READY` session。
- 时间戳、RGB/depth 配对、位姿和动作可对齐；同步偏差、丢帧、无效深度、定位缺失写入 `quality_flags`。
- PointNav/ObjectNav 的成功由独立真值和停止区域判定，不能只看模型 STOP 或接口返回值。
- 测试、验证和训练按场景/路线/物体实例隔离，失败、超时和人工接管记录不能静默删除。

## 9. 当前实现的边界

本目录的录制、上传、CPFS 同步和只读回放是可运行的最小骨架；它不会自动把 MCAP 转成 MP4，也不会自动解析所有厂商自定义消息。正式上线前仍需要在目标机器人上做一次小批试采，确认真实 topic 类型、深度单位/配准、`tracked_pose` 可用性、头部动态外参和 CPFS 写权限，然后再接入后处理 worker 生成 `frames.jsonl、trajectory.jsonl、head_rgb.mp4、chassis_rgb.mp4、metrics.json`。
