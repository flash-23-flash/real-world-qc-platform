# VLN 真机数采与回传 SOP

版本：v0.1.1｜适用：ROS 2 / PointNav / ObjectNav / VLN
代码：[vln-realworld-recorder](http://gitlab.example.invalid/vln-research/vln-realworld-recorder)
发布：`v0.1.1`；新机器按固定版本部署，不能只复制旧机器的账号和目录。

## 1. 链路与职责

```text
机器人 ROS 话题
    │ 校验 / 分类勾选
    ▼
机器人 MCAP 原始包 + 任务结果
    │ 正常关包 → LOCAL_READY → manifest / SHA-256
    ▼
MinIO 上传 → _SUCCESS
    │ 开发机后台下载、逐文件校验
    ▼
CPFS 原始数据 + CPFS_READY + 签名回执
    ├── 机器人验证回执 → 自动清理已归档载荷
    └── 开发机生成时间线索引 → 网页回放 / 人工提示词标注
```

原始数据上传优先，机器人端不做整包转码、不重复打 tar。CPFS 校验和签名完成后即可清理机器人载荷，不必等视频转码或索引结束。原始录包不被人工标注覆盖。

- 平台管理员：维护 MinIO、CPFS、签名私钥和统一回放服务。
- 机器人管理员：部署代码、配置本机话题/目录/公钥、完成新机验收。
- 数采人员：校验、录制、填写结果、检查回传状态。
- 标注人员：回放复核、填写语言指令、审核并导出。

## 2. 新机准入检查

登记唯一 `robot_id`（字母/数字/下划线/短横线）、型号、ROS 版本、容器名、传感器配置、定位来源、地图与标定版本、数据负责人。不要多台机器共用一个 robot_id。

在机器人宿主机检查：

```bash
hostname
df -h
docker ps
timedatectl
docker inspect <ROS容器名> --format '{{json .Mounts}}'
docker inspect <ROS容器名> --format '{{.HostConfig.NetworkMode}}'
```

要求：

- 当前实现面向 Linux + ROS 2；已有启动脚本识别 Jazzy/Humble/Iron 与 EX001 overlay。其他发行版/overlay 要按实际环境适配后验收，不保证所有型号零配置。
- ROS 容器内有 `ros2 bag record`、MCAP storage 插件、`rclpy`、`yaml` 及需要的自定义消息包。
- 实际输出所在文件系统至少有 25 GB 可用空间；这只是启动门槛，不代表足够录 20 分钟。
- 容器内到 MinIO 可达；MinIO 权限覆盖本机上传前缀、读取校验回执以及上传检查需要的操作。
- 宿主机与容器能访问同一服务端口。优先沿用已验证的 host 网络容器；bridge 网络须由管理员另行配置端口可达性。
- 不重启运行中的 ROS、不替换系统 NumPy/ROS 包、不为安装录制工具重建正在工作的容器。

## 3. 下载与安装代码——每台机器人执行

以下示例使用 `/home/robot/flash/auto_pipeline`，实际用户名/目录不同就整套替换。首次安装使用新目录；若已经有旧安装，先确认没有录制/待提交结果，再由管理员安排升级，不能覆盖正在运行的目录。

宿主机：

```bash
mkdir -p /home/robot/flash
git clone --branch v0.1.1 \
  http://gitlab.example.invalid/vln-research/vln-realworld-recorder.git \
  /home/robot/flash/auto_pipeline
cd /home/robot/flash/auto_pipeline
git rev-parse HEAD
cp robot_profile.example.json robot_profile.json
cp recorder_integrated/config/rec.conf recorder_integrated/config/rec.local.conf
chmod +x record recorder_integrated/scripts/run_web.sh
```

代码下载需要能访问公司 GitLab；不通时可在授权开发机下载同一 tag 后传到机器人，不能用浏览器压缩包替代版本登记。

在 `robot_profile.json` 中修改：

| 配置项 | 填写规则 |
| --- | --- |
| robot_id | 本机唯一 ID，如 robot_02 |
| pipeline_root | 容器内代码路径，建议与宿主机相同 |
| output_root | 容器内的持久化录包目录；核对它实际落在哪块磁盘 |
| ros_container | 本机正在提供 ROS 话题的容器名 |
| pipeline_python | 容器内回传 venv 的 Python，如 /home/robot/flash/.venv/bin/python |
| recorder.host / port | 默认 127.0.0.1 / 8081 |
| recorder.config | recorder_integrated/config/rec.local.conf |
| recorder.task | recorder_integrated/config/navigation_task.json |
| recorder.all_topics | false，禁止无意开启全话题录制 |
| receipt_public_key | 管理员提供的 CPFS 回执公钥路径 |
| minio | 现有 endpoint、bucket、prefix、region 和 TLS 设置 |
| storage_policy | 默认保留 20 GB、22 GB 停录、25 GB 启录、50 GB 未清理上限 |

保留模板其他字段，不要把用户名、MinIO 密钥或 SSH 密码放进 profile。

### 3.1 容器路径与依赖

`record` 在宿主机调用 `docker exec`；代码、profile、凭据和输出目录必须在容器内存在。先检查路径映射，不能假设宿主机下载后容器自然能看到。

已共享挂载时直接使用。没有共享代码路径时，首次安装可以复制到容器（只复制发布代码，不复制原始数据）：

```bash
export VLN_ROS_CONTAINER='实际ROS容器名'
docker exec "$VLN_ROS_CONTAINER" mkdir -p /home/robot/flash/auto_pipeline
docker cp /home/robot/flash/auto_pipeline/. \
  "$VLN_ROS_CONTAINER":/home/robot/flash/auto_pipeline/
docker exec -it "$VLN_ROS_CONTAINER" bash
```

接下来在容器内执行：

```bash
cd /home/robot/flash/auto_pipeline
python3 -m venv /home/robot/flash/.venv
/home/robot/flash/.venv/bin/python -m pip install -r requirements-robot.txt

# 用实际发行版替换 humble；如有自定义消息，再 source 本机 overlay
source /opt/ros/humble/setup.bash
/usr/bin/python3 -c 'import rclpy, yaml; print("ROS recorder imports OK")'
ros2 topic list -t
ros2 bag record --help
```

缺少 venv/ROS/MCAP 插件时由管理员在维护窗口补齐。不要直接在运行中的系统环境执行大规模依赖升级。

输出目录应使用已有持久化挂载。仅存在容器可写层的录包会占宿主机根盘，也会受容器删除影响；正式数采前必须记录这一风险并安排持久化。录制进程无须发布运动命令。

### 3.2 凭据和回执公钥

在容器内的 `pipeline_root/credentials.json` 私下配置，结构为：

```json
{
  "MINIO_ACCESS_KEY": "<管理员分配的访问密钥>",
  "MINIO_SECRET_KEY": "<管理员分配的秘密密钥>"
}
```

配置后 `chmod 600 credentials.json`。必须使用 MinIO 对象访问凭据，不能把 SSH 密码直接当作 MinIO 密钥。不要在聊天、录包、提交或日志里展示它。

从现有 CPFS 服务管理员取得匹配的 Ed25519 公钥，保存为 profile 指定的普通文件（非符号链接），核对管理员提供的指纹。只分发公钥；私钥不能发到机器人。接入现有系统时不要重新生成密钥对。

## 4. 配置话题与新机验收

`rec.conf` 是含导航及可选操作数据的示例目录；前端默认选择导航分组，腕部相机、机械臂/夹爪单独勾选。`navigation.conf` 是严格导航白名单，不含夹爪/腕部条目；采用它时勾选腕部分组也不会凭空生成对应话题。

先根据实际 `ros2 topic list -t` 修改本机 `rec.local.conf`：

- 图像：头部/胸部/底盘 RGB，按需增加左右腕部图像。
- 深度与几何：深度、CameraInfo、TF、odom、tracked_pose。
- 导航：底盘速度、局部/计划轨迹（如机器人实际发布）、LiDAR、IMU。
- 可选操作：机械臂/夹爪状态、末端位姿、控制命令。
- 任务：任务指令及结果事件。

话题名、消息类型、QoS 和相机角色按真机确认。不能把示例里的 camera1/camera3 自动认定为其他机型的左右腕相机。关键话题应设为必需；示例中的可选配置不能代替验收。

首次正式采集前，做 30–60 秒静止试录，验证：

1. 必需话题持续收消息；不是仅在 topic list 出现。
2. 录包正常关闭，有 metadata 和消息数量；图像/深度可解码，位姿/TF方向正确。
3. 任务文本中文正常，结果字段与操作者输入一致。
4. MinIO → CPFS 校验完成；网页能看到本机 ID 和新 run。
5. 拖动时间轴可看到数据；缺失话题明确标缺失，不伪造。
6. CPFS 验签后本机状态变为 cleaned，原始数据在 CPFS 仍可读取。
7. 记录版本、话题表、实测速率、磁盘占用和异常。

试录只被动订阅话题，不自动让机器人移动。实际运动必须由现场人员遵循机器人安全规程控制。

## 5. 数采人员日常操作

在机器人宿主机启动：

```bash
cd /home/robot/flash/auto_pipeline
VLN_PROFILE=/home/robot/flash/auto_pipeline/robot_profile.json \
  bash ./record
```

机器人桌面打开 `http://127.0.0.1:8081/`（非默认端口用 profile 配置）。启动器只启动录制页面和回传 worker，不会立即开始录制。

顺序：

1. 填写清晰的任务指令和可选 bag 名称，确认不是问号/乱码。
2. 勾选需要的话题分类；纯导航取消腕部相机、机械臂和夹爪。
3. 设置录制时长，如 20 分钟；不填写则按手动停止。
4. 点击“校验”；检查必需话题与磁盘状态。
5. 点击“开始录制”；观察当前时长、体积、写入速率、剩余空间。
6. 手动结束前先填写任务结果：成功、失败、部分完成或无法判定；非成功要写原因，再点击“完成录制”。
7. 定时/磁盘保护自动停录时，补填结果并提交；仅停录尚未提交结果不会进入正常回传队列。
8. 查看历史包状态直到 CPFS 校验完成；不需要点击“完成本步”，不手动打 tar 或复制包。

任务成功不等于录制完成、上传成功或模型发出 STOP。失败、超时、接管必须如实标注。

## 6. 磁盘策略与状态判读

默认按十进制 GB 计算：

| 条件 | 行为 |
| --- | --- |
| 可用空间不足 25 GB | 拒绝新录制 |
| 可用空间接近 22 GB，或写入速率预测即将触线 | 安全关闭本程序拥有的 rosbag |
| 20 GB | 目标保留空间，不是可以精确保证的剩余量 |
| 本地未清理原始数据达到 50 GB | 拒绝新增/触发保护 |
| 保护触发后 | 等相关数据验签清理且空间恢复，再人工重新开始 |

其他进程仍可能大量写盘，所以阈值是保护措施，不保证磁盘永远不会满。保护不会关闭 ROS、驱动或其他人的录制进程。

```text
recording → awaiting_result/完成提交 → LOCAL_READY
→ hashing/uploading → awaiting_cpfs → cpfs_verified → cleaned
                                      └→ retry_wait/error：保留源数据
```

`awaiting_cpfs` 表示 MinIO 已上传但 CPFS 回执未到；`cleaned` 表示已验证回执并清理允许删除的本机载荷。小体积元数据/清理记录可保留用于追踪。旧协议包不一定支持自动清理。

查看状态（在能访问对应路径的容器内）：

```bash
curl -s http://127.0.0.1:8081/api/status
cat /home/robot/flash/recordings_auto/<robot_id>/<date>/<run_id>/return_status.json
tail -n 60 /home/robot/flash/recordings_auto/_worker/return_worker.log
df -h /home/robot/flash/recordings_auto
```

禁止根据“MinIO 有文件”就手工删除、禁止删正在录制的目录。不要把磁盘容量与 RAM 内存混淆。

## 7. 开发机集中服务——管理员一次性部署

已有集中服务时只检查它覆盖新 robot_id，不能再启动第二套 worker、重新生成现有密钥或改动现有数据路径。机器人都使用统一 bucket/prefix，worker 不指定 `--robot-id` 即扫描全部机器人。

全新部署示例（`VLN_DEV_BASE` 必须改成已授权的 CPFS 目录）：

```bash
export VLN_DEV_BASE=/opt/vln-data/USERS/<账号>/vln-platform
mkdir -p "$VLN_DEV_BASE"
git clone --branch v0.1.1 \
  http://gitlab.example.invalid/vln-research/vln-realworld-recorder.git "$VLN_DEV_BASE/code"
cd "$VLN_DEV_BASE/code"
python3 -m venv "$VLN_DEV_BASE/.venv"
"$VLN_DEV_BASE/.venv/bin/python" -m pip install -r requirements-dev.txt
mkdir -p "$VLN_DEV_BASE/data" "$VLN_DEV_BASE/state" \
  "$VLN_DEV_BASE/timeline/cache" "$VLN_DEV_BASE/annotations" "$VLN_DEV_BASE/keys"
```

仅在真正首次部署、没有现存密钥时生成；有文件必须先停下核对，不能覆盖：

```bash
test ! -e "$VLN_DEV_BASE/keys/cpfs_receipt_ed25519.pem" || exit 1
test ! -e "$VLN_DEV_BASE/keys/cpfs_receipt_ed25519.pub.pem" || exit 1
umask 077
openssl genpkey -algorithm ED25519 -out "$VLN_DEV_BASE/keys/cpfs_receipt_ed25519.pem"
openssl pkey -in "$VLN_DEV_BASE/keys/cpfs_receipt_ed25519.pem" -pubout \
  -out "$VLN_DEV_BASE/keys/cpfs_receipt_ed25519.pub.pem"
chmod 600 "$VLN_DEV_BASE/keys/cpfs_receipt_ed25519.pem"
sha256sum "$VLN_DEV_BASE/keys/cpfs_receipt_ed25519.pub.pem"
```

通过受保护的服务配置设置 `MINIO_ENDPOINT / MINIO_BUCKET / MINIO_PREFIX / MINIO_REGION / MINIO_SECURE / MINIO_ACCESS_KEY / MINIO_SECRET_KEY`。CPFS worker 不直接读取机器人 credentials.json。TLS 设置应与现有服务器一致，不为省事关闭证书验证。

以下命令分别作为两个受管理的后台服务运行（首次联调可分两个终端运行）：

```bash
"$VLN_DEV_BASE/.venv/bin/python" "$VLN_DEV_BASE/code/cpfs_pipeline_worker.py" \
  --dest "$VLN_DEV_BASE/data" --state-dir "$VLN_DEV_BASE/state" \
  --receipt-private-key "$VLN_DEV_BASE/keys/cpfs_receipt_ed25519.pem" \
  --timeline-root "$VLN_DEV_BASE/timeline" \
  --timeline-python "$VLN_DEV_BASE/.venv/bin/python" \
  --timeline-script "$VLN_DEV_BASE/code/timeline_index.py"
```

```bash
"$VLN_DEV_BASE/.venv/bin/python" "$VLN_DEV_BASE/code/timeline_server.py" \
  --root "$VLN_DEV_BASE/data" --cache "$VLN_DEV_BASE/timeline/cache" \
  --annotations-root "$VLN_DEV_BASE/annotations" --port 8091
```

服务账号需要 CPFS 写权限、MinIO 下载/枚举和回执写权限。回放数据根、cache、annotations 三者必须分开。缓存和标注目录也要纳入备份与容量管理。

当前原始 MCAP 时间线索引可在非 ROS 开发机运行；自定义消息和未支持类型须先用试录验证，未知数据不承诺已有专用可视化。本地离线单测不能代替新机端到端验收。

## 8. 本机网页回放与提示词标注

在当前电脑建立 SSH 隧道（替换开发机登录名/IP，若已有隧道则复用）：

```bash
ssh -N -o ExitOnForwardFailure=yes -L 8093:127.0.0.1:8091 <开发机SSH别名或用户@地址>
```

浏览器打开 `http://127.0.0.1:8093/`。这是隧道本地端口，不是 CPFS 的公开网址；机器人桌面录制页是另一个服务。

操作：选择录制 → 拖动时间轴/播放 → 检查图像、深度、轨迹、状态 → 填写整条记录的语言提示词、任务类型、语言和标注人 → 保存 draft → 复核 approved → 导出 JSONL。

标注保留修订记录，并发修改会提示冲突。当前标注粒度是整条录制，不是逐帧/片段标注；导出 JSONL 仍需数据转换器适配和训练集划分，不能仅凭输入提示词就宣称可直接训练。

## 9. 故障与验收规范

| 现象 | 处理 |
| --- | --- |
| 页面正常但 worker 不断重启 | 检查公钥是否存在、venv 依赖、MinIO 配置、worker 日志 |
| 校验找不到话题 | 核对容器、ROS_DOMAIN_ID、overlay、类型、QoS及话题白名单 |
| 任务出现问号 | 重新输入 UTF-8 文本；仅含问号内容会被拒绝，已经损坏的文本不能自动恢复 |
| 录制结束但未回传 | 检查结果是否已提交、LOCAL_READY、metadata 和 worker |
| awaiting_cpfs 很久 | 查开发机 worker_status.json、网络/权限/校验日志；不删机器人源文件 |
| CPFS 已归档但网页未就绪 | 区分原始归档与时间线索引阶段，检查索引环境/缓存 |
| 空间保护触发 | 停止新增，等待上传、CPFS 验签及自动清理，不提高阈值强行录制 |

每批记录至少登记：robot_id、run_id、代码版本、场景/任务、时间、话题范围、时长、原始体积、任务结果、回传状态、质量问题。标定、同步、定位质量独立验收。

训练/验证/测试按场景、路线和物体实例分组，不能按相邻帧随机拆分。失败记录保留，不作为成功 STOP 示范。

## 10. 代码位置与升级

| 内容 | 文件 |
| --- | --- |
| 宿主机启动 / 容器启动 | record / start_record_auto.py |
| 本机配置 | robot_profile.example.json / robot_profile.py |
| 录制服务 / 分类 / 磁盘保护 | recorder_integrated/scripts/web_recorder.py / recorder_topics.py / recorder_storage.py |
| 录制 UI | recorder_integrated/static/ |
| 回传 / 验签清理 | robot_return_worker.py / robot_verified_cleanup.py / cpfs_receipt.py |
| CPFS 同步 / 回执 | cpfs_pipeline_worker.py / sync_cpfs_session.py / publish_cpfs_receipt.py |
| 时间线回放 / 索引 | timeline_server.py / timeline_index.py / replay_static/ |
| 提示词标注 | timeline_annotations.py / replay_static/timeline_annotations.js |
| 离线测试 | tests/run_tests.py |

`deploy_protected_recorder.py` 是旧环境分阶段更新辅助工具，含历史站点默认值；首次新机部署按本 SOP 进行，不直接运行其默认目标。

发布采用版本 tag + MR；升级前确认无活动录制/待提交结果，备份本机 profile/话题配置，验证新版本后再切换。不要提交密钥、robot_profile.json、原始包或日志。禁止对共享仓库强制推送。

离线自测：

```bash
python -m pip install -r requirements-dev.txt -r requirements-test.txt
python tests/run_tests.py
```

Windows 会跳过 Linux 专用验签路径/锁测试；Linux 部署时需再次运行。浏览器 fixture 测试另见 tests/test_timeline_frontend.py，不能把 mock 单测当作真实 ROS 全链路已验收。
