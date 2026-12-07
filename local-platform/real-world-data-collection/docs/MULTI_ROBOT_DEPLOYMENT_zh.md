# 多机器人真机数据回传与统一回放

> 2026-10-14 现场核查后的实际网址、已上传脚本与恢复步骤，以 [四台机器人录制与服务恢复](FOUR_ROBOT_RECORDING_GUIDE_zh.md) 为准。90（旧机）已临时使用宿主机 `/home/robot/flash/recordings_local/vln-recordings/`，磁盘与回传检查通过；381 当前仍需接回原外接盘。613 换网后 SSH 地址为 `PRIVATE_NETWORK_HOST`，录制入口已恢复为机器人桌面的 `http://127.0.0.1:8081/`，网页、磁盘和回传进程检查通过，本轮未触发真实录制；431 仍只绑定公司 IP，不能使用下文通用示例中的 localhost。旧 USERS 目录已无法写入，旧两台接收器已独立恢复到 SHARE 下的 `vln-recordings-legacy`；接收器恢复命令见 [服务器接收恢复说明](fleet_ops_20261014/SERVER_RECEIVER_RECOVERY_zh.md)。不要执行下文旧的全量 `manage_dev_services.py start`，它会与当前按机器人隔离的接收器冲突。

本方案把录制端做成“同一套代码、每台机器一个 profile”，所有机器使用同一个 MinIO bucket/prefix，开发机统一同步到 CPFS，回放网页自动汇总并支持按 `robot_id` 筛选。

## 613 / 431 部署（2026-10-13）

本节为这两台机器的当前配置；后文的单根目录示例保留用于旧部署。

| 机器人 ID | 机器人端录制网页 | 独立容器 |
| --- | --- | --- |
| `613` | `http://127.0.0.1:8081/` | `vln-recorder-613` |
| `431` | `http://PRIVATE_NETWORK_HOST:8081/` | `vln-recorder-431` |

613 应在本机或 RustDesk 中的机器人浏览器打开 localhost 地址，换 Wi-Fi 不再更改录制网址；SSH 地址仍须按新网络更新，当前为 `xr@PRIVATE_NETWORK_HOST`。公司存储服务的网络连通性需另外确认。

- 打开网页，填写真实任务指令并检查话题后，人工点击开始录制。启动服务、机器重启或检查话题均不会自动开始录制，也不会发送运动命令。
- 录制服务使用现有本地 ROS 镜像运行在独立容器中，不重启原来的导航、定位、相机容器。Docker 配置 `restart=unless-stopped`；也可执行 `bash /home/robot/flash/record` 恢复已停止的录制网页。
- 宿主机持久目录为 `/home/robot/flash/recordings_auto/<robot_id>/<日期>/<run_id>/`，不是容器临时层。代码及权限受限的凭据位于 `/home/robot/flash/auto_pipeline/`；不要把凭据复制到文档或网页。
- 新原包经 MinIO 回传至 `/opt/vln-data/SHARE/flash/vln-recordings/raw/<robot_id>/<日期>/<run_id>/`。CPFS 完整文件校验并签名回执后，才清理对应本机原包；回传失败或没有有效回执时不清理。旧原包和 Episode 不搬动。
- 两台均启用磁盘保护：保留 20 GB，低于 22 GB 停止录制，恢复至 25 GB 才解除空间阻塞；未回传积压上限 50 GB。部署时 613 仅约 32 GB 可用，请留意网页磁盘状态。
- 613 / 431 使用独立 CPFS 接收进程 `cpfs_new_robot_worker.py`，仅扫描这两个机器人前缀。状态、日志、索引缓存位于开发机 `/opt/vln-workspace/vln-recorders-613-431/`，避免旧 USERS 目录配额耗尽影响新回传。不要同时启动会接收这两个前缀的旧全量接收进程。
- 现有回放和质检通过管理员配置 `VLN_RECORDING_SOURCES_CONFIG` 关联新目录，保留旧数据库根、原记录 ID 和审核记录。只允许指定的两个 `raw/<robot_id>` 根；新索引使用独立缓存。接收端以 SHARE 为直接根，不能继承该旧根映射配置。
- 上线验证使用网页、话题订阅、MinIO 认证及空队列接收检查；没有替用户录制测试包。完整上传、校验、清理链路需在首条真实录制结束后核验。

## 数据流

```text
┌──────────────────────┐
│ 任意机器人 A/B/C      │  每台机器仅修改 robot_profile.json
│ ROS2 + integrated     │
│ recorder              │
└──────────┬───────────┘
           │ stop 后生成 episode/manifest/_SUCCESS
           ▼
┌──────────────────────┐
│ MinIO                 │ s3://<bucket>/<prefix>/raw/<robot_id>/<date>/<run_id>/
│ 统一入口              │ 机器人只需对象写权限
└──────────┬───────────┘
           │ CPFS worker 定时扫描全部 robot_id
           ▼
┌──────────────────────┐
│ CPFS                  │ /opt/vln-data/.../vln-recordings/raw/<robot_id>/...
│ SHA256 校验 + READY   │ 仅完整包写入 CPFS_READY
└──────────┬───────────┘
           ▼
┌──────────────────────┐
│ replay_server :8093  │ 只读 API + MP4/JSONL 文件
│ 网页                  │ /api/robots、/api/runs?robot_id=...
└──────────────────────┘
```

网页只展示同时具备 `_SUCCESS` 和 `CPFS_READY` 的记录；记录完成不等同于任务成功，任务结果看 `task_success`。

## 每台机器人需要的配置

复制 `robot_profile.example.json` 为机器人上的 `robot_profile.json`，至少修改：

```json
{
  "robot_id": "ex001_robot7",
  "pipeline_root": "/home/robot/flash/auto_pipeline",
  "output_root": "/home/robot/flash/recordings_auto",
  "ros_container": "ex001_turing-localization-1",
  "recorder": {
    "port": 8081,
    "config": "/home/robot/flash/auto_pipeline/recorder_integrated/config/rec.conf",
    "storage": "mcap"
  },
  "minio": {
    "endpoint": "<minio-host>:9000",
    "bucket": "vln-test",
    "prefix": "vln-recordings",
    "region": "us-east-1",
    "secure": false
  }
}
```

`robot_id` 必须全局唯一，只允许字母、数字、下划线和连字符；不要使用 IP 作为唯一标识。不同机器人若 ROS 话题不同，复制并修改各自的 `recorder.config`，不修改公共 Python 代码。MinIO 密钥单独放在权限为 `600` 的 `credentials.json` 或环境变量中，不能写入 profile、Git 或网页。

## 机器人端操作

1. 将 `artifacts/vln_realworld_pipeline_20260918/`（或发布包）放到每台机器的 `pipeline_root`，并把 profile 和私有 `credentials.json` 放好。
2. 把公共入口复制为 `/home/<user>/flash/record`，或设置：

   ```bash
   export VLN_PROFILE=/home/<user>/flash/auto_pipeline/robot_profile.json
   export VLN_ROS_CONTAINER=<profile 中的容器名>
   ```

3. 测试人员执行：

   ```bash
   bash /home/<user>/flash/record
   ```

   然后打开 `http://127.0.0.1:8081`（远程操作时通过 SSH 隧道访问），先检查话题，再填写 PointNav/ObjectNav 任务，点击开始录制。

4. 任务结束后点击完成并填写任务成功/失败；不要把超时、急停或人工接管的最后一帧标成成功 STOP。录制服务会保留本地 session，并由回传 worker 上传到 MinIO。

## 开发机端服务

开发机只部署一份 CPFS worker 和一份回放服务。`manage_dev_services.py` 默认不传 `--robot-id`，因此会扫描 `raw/` 下的全部机器人；若需要隔离某一台，可在 `settings.json` 设置 `scan_robot_id`。

```bash
python manage_dev_services.py start --root /opt/vln-data/USERS/flash/vln-pipeline
python manage_dev_services.py status --root /opt/vln-data/USERS/flash/vln-pipeline
```

服务读取：

- `settings.json`：`data_root`、`replay_port` 等非敏感配置；
- `credentials.json`：MinIO 读权限，权限必须为 `600`；
- `state/worker_status.json`：同步心跳与计数；
- `state/sessions.json`：按 MinIO session key 的重试状态；
- `logs/sync.log`、`logs/replay.log`：排查失败原因。

默认长期目录为：

```text
/opt/vln-data/USERS/flash/vln-recordings
```

## 网页查看

通过 SSH 隧道把开发机的 `127.0.0.1:8093` 映射到本机，然后打开 `http://127.0.0.1:8093/`。网页提供：

- 全部机器的记录列表；
- 按 `robot_id` 筛选；
- 任务成功/失败和终止原因；
- 多相机 MP4 回放；
- 轨迹、位姿、命令、关节 JSONL 的时间轴查看；
- 原始文件和 manifest 下载。

新增机器不需要改网页，只要它上传到同一 prefix 且 `episode.json` 写入唯一 `robot_id`，回放服务下一次轮询即可发现。

## 关键代码位置

| 模块 | 文件 | 作用 |
| --- | --- | --- |
| 机器人配置 | `robot_profile.py`、`robot_profile.example.json` | 读取每机 ID、容器、路径、端口和非敏感 MinIO 配置 |
| 启动入口 | `record`、`start_record_auto.py` | 读取 profile，启动/复用 recorder |
| 录制器 | `recorder_integrated/scripts/web_recorder.py` | ROS 话题检查、MCAP、episode/events/manifest |
| CPFS 同步 | `cpfs_pipeline_worker.py`、`sync_cpfs_session.py` | 扫描全部机器人、下载、SHA256 校验、重试、CPFS_READY |
| 派生回放 | `prepare_multimodal_replay.py`、`derive_multimodal.py` | MP4、轨迹、关节和命令数据准备 |
| 回放服务 | `replay_server.py` | 只读 API、文件 Range 请求、按机器人筛选 |
| 回放页面 | `replay_static/index.html` | 多机记录列表、筛选、视频和时间轴 |
| 开发机守护 | `manage_dev_services.py` | 启停 worker/replay 两个用户态服务 |

## 上线验收

- 两台机器人使用不同 `robot_id` 各录制一条，确认 CPFS 出现两条不同路径；
- 网页“全部机器人”显示两条，筛选后各只显示一条；
- 同名 `episode_id` 不会互相覆盖，详情与视频下载仍能打开；
- 中断或缺少 `_SUCCESS` 的目录不出现在网页；
- MinIO 暂时不可用时，worker 进入 retry_wait，恢复后自动补传；
- 回放服务只读，不暴露底盘控制、急停或任务启动接口。
