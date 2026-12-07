# Recorder 自动回传与多模态回放

## 录制人员如何使用

在机器人 Ubuntu 桌面的终端执行 `bash /home/robot/flash/record`。
这是新部署的集成版入口，未覆盖其他既有 record 启动器。仓库另提供可选的 `Record-Auto.desktop` 快捷方式模板；本次未完成桌面安装确认。
脚本会启动/复用集成 recorder，并自动启动录后处理队列。原有 8080 服务不动；新版位于机器人本机 `http://127.0.0.1:8081`。

1. 点击话题校验。头部压缩 RGB 是必需项，其余可选话题缺失不会阻止录制。
2. 填写任务说明、步骤，点击开始录制。**仅打开 Record 不会立即录包，也不会驱动机器人。**
3. 按实际操作完成各步骤，结束录制。任务是否成功由人工独立标注，可保持“未判定”。
4. 原始包关闭后后台自动派生、上传；页面显示排队、处理中、上传中、MinIO 已上传或重试。
5. Windows 打开回放网页；CPFS 校验和浏览器转码完成后，新记录自动出现在列表，无需手工同步。

“已上传 MinIO”不等于“CPFS 已就绪”。后者可在回放网页的后台服务状态查看。
弃用/异常中断的录制保留本地原始数据，但本版不自动提交为正常样本。

## Windows 查看

当前本机回放地址：`http://127.0.0.1:8093/`。

本机隧道关闭后，在 Windows PowerShell 保持以下命令运行：

```powershell
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 127.0.0.1:8093:127.0.0.1:8093 new-dev-01
```

若提示端口占用且网页能打开，已有隧道运行，不必重复启动。不要直接双击 HTML；网页需要回放 API。
机器人 recorder 的 8081 和 Windows 回放的 8093 是不同机器上的服务。

## 部署位置

| 位置 | 用途 |
| --- | --- |
| 机器人宿主 `/home/robot/flash/record` | 人员启动入口，进入既有 ROS 容器启动服务 |
| 容器 `/home/robot/flash/auto_pipeline` | recorder、派生器、上传队列、私有配置、日志 |
| 容器 `/home/robot/flash/recordings_auto/<robot>/<date>/<run>` | 原始 ROS 包、派生文件、状态；上传后不自动删除 |
| 开发机 `/opt/vln-data/USERS/flash/vln-pipeline` | 用户态守护服务、代码、独立 Python 环境、私有配置、日志 |
| CPFS `/opt/vln-data/USERS/flash/vln-recordings/raw/<robot>/<date>/<run>` | 校验后的长期记录及浏览器副本 |

数据顺序：recorder 关闭 ROS bag → `LOCAL_READY` → 机器人离线派生 → MinIO 文件/manifest → `_SUCCESS` → 开发机下载并校验 SHA256 → `CPFS_READY` → H.264 浏览器副本 → 本机网页自动发现。

## 当前数据支持

| 数据 | 典型话题 | 保存/回放 |
| --- | --- | --- |
| 头/底盘/胸部 RGB | `/camera_{head,chassis,chest}_front/color/image_raw/compressed` | 原始压缩图像入包；五路视频可切换 |
| 两个腕部相机 | `/camera1/usb_cam1/image_raw/image_compressed`、`/camera3/usb_cam3/image_raw/image_compressed` | 视频保留 camera1/3 名称，不猜测左右映射 |
| 深度、标定 | 头部/底盘 `/depth/image_raw`、`camera_info` | 原始数值深度、CameraInfo 入包；可用16位深度每2秒导出关键帧，每路最多30帧 |
| 底盘位姿 | `/odom`、`/tracked_pose` | 全量 JSONL；网页二维轨迹与时间光标；不同坐标系不直接叠加 |
| 双臂/夹爪/头/升降关节反馈 | `/<part>/joint_states`、`/joint_states` | 全量名称、位置、速度、effort；网页关节表与曲线 |
| 末端位姿 | `/left_arm/end_pose`、`/right_arm/end_pose` | PoseStamped 原始包及 poses.jsonl；网页显示当前采样位姿，可下载全量 |
| 控制指令 | `/chassis/cmd_vel`、`*/commands`、`*/pose_cmd`、`/x2robot/action/arm*`、JointTrajectory 类话题 | commands.jsonl 原消息；与实际关节反馈分开显示，静止时可能为空 |
| TF、雷达、IMU、任务步骤 | `/tf`、`/tf_static`、`/livox/*`、任务 String 话题 | 原始包保留；TF可解析索引，不宣称网页已支持点云/3D机器人动画 |

原始数据完整保存；网页为流畅显示会对长 JSONL 有界采样，明确显示计数和截断提示。关节曲线不是机械臂三维模型动画，控制命令不是执行真值。记录的操作数据仍需操作人员实际执行任务才能验证动作覆盖。

RGB 以采集时间戳推算平均帧率，避免旧实现“约30Hz采集、15fps编码”导致两倍慢放。当前采用平均恒定帧率，并非逐帧可变帧率重建；跨设备同步误差需另行质检。

## 开发机后台维护

守护进程自动重启异常退出的同步 worker 和网页服务；断开 SSH 不影响后台运行。该开发机无 systemd/cron，**当前不承诺实例重启后自动恢复**。实例重启后执行：

```bash
PIPELINE=/opt/vln-data/USERS/flash/vln-pipeline
"$PIPELINE/.venv/bin/python" "$PIPELINE/code/manage_dev_services.py" start --root "$PIPELINE"
```

查询状态：

```bash
PIPELINE=/opt/vln-data/USERS/flash/vln-pipeline
"$PIPELINE/.venv/bin/python" "$PIPELINE/code/manage_dev_services.py" status --root "$PIPELINE"
tail -n 40 "$PIPELINE/logs/sync.log"
tail -n 40 "$PIPELINE/logs/replay.log"
```

机器人查看当前录后状态：

```bash
docker exec ex001_turing-localization-1 curl -s http://127.0.0.1:8081/api/status
docker exec ex001_turing-localization-1 tail -n 40 /home/robot/flash/auto_pipeline/logs/recorder.log
```

单条记录的 `return_status.json`、`derive.log` 在对应录制目录；完整原始 bag 可重放和重新派生。
后台依次处理，长录制/弱网可能需要较长时间；不要把 MinIO 上传成功误解为即时播放就绪。

## 完整性与权限边界

- 使用已有权限，MinIO 显式设置 `region=us-east-1`，机器人上传不请求 bucket list/location。
- 机器人上传密钥和开发机只读同步凭据分开保存在私有配置，权限600；不写进源代码、数据清单或网页。
- MinIO 使用现有内网 HTTP；回放仅监听开发机 loopback，Windows 通过 SSH 隧道访问。当前不是带账号体系的公网服务。
- 完成标记最后发布；每个文件校验 SHA256；断网自动退避重试，原始数据不自动清理。
- 已完成原始 manifest 文件不修改；浏览器 H.264 是单独生成的副本。
- 中断的已认领 CPFS 发布目录保留到隐藏诊断目录后重新同步，未知已有目录拒绝覆盖。
- 不执行底盘或机械臂动作；本次验证为被动传感器录制。
- 本次未更改 Docker 挂载；机器人容器重建前应确认本地待上传记录已经回传，尚未确认容器目录的独立持久卷配置。

## 本次实测结果

新会话：`auto_pipeline_passive_smoke_20260921_162646_658ae6e1`。

- 实际录入约5秒相机数据，25个归档文件共128,098,962字节，原始bag目录98,234,132字节。
- 五路 RGB 均生成浏览器 H.264 并在本机 Edge 实际播放、拖动及切换成功。
- 轨迹724条（map/odom分组），关节反馈7,532条，末端位姿2,441条；控制命令49条，来自底盘已有 `/chassis/cmd_vel`。
- 未发送任何运动控制指令，但机器人可能同时由现有控制链路运行；“被动采集”不代表机器人必然静止。
- 此段没有机械臂操作命令，因此本次验证证明了双臂反馈/末端数据回放，机械臂主动操作指令覆盖仍需人员实际操作验证。
- 录制于2026-09-21 16:26:54（北京时间）关闭，16:28:44上传完成，16:29:16网页就绪；本段录后耗时约2分22秒，不是实时直播。
- `task_success=null`；完整性标记没有被误当成任务成功。
- 本机117项回归（1项Linux专用测试跳过），开发机36项同步/恢复测试通过，含Linux进程退出后锁释放。

本机真实网页验证结果：`auto_multimodal_browser_check.json`；截图：`auto_multimodal_replay_verified.png`。
