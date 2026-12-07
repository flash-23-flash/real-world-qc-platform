# 真机数据采集与质检归档

本仓库覆盖机器人端录制、导航客户端、回传、MCAP/InternNav 转换、回放、质检和运维工具。初始归档时间见 [`archive_manifest.json`](archive_manifest.json)，后续修改以 Git 提交历史为准。

**维护入口**　机器人端使用 [采集服务部署指南](docs/robot_one_click_deploy_zh.md)。质检工作台、后台转换、回放索引和统计看板使用 [质检平台服务指南](services/qc/README.md)。

新机器先看第 4 节和[完整机器端一键部署指南](docs/robot_one_click_deploy_zh.md)。指南包含系统依赖、EX001/EX002、Docker 挂载、回传接入、DAgger 手动放行、升级、现场验收及常见问题。

本仓库只保存源码、测试、配置模板和操作文档，不保存任何原始录制、MCAP/db3/MP4、Episode 成品、运行数据库、日志、截图或密钥。机器地址、共享存储路径和公网入口已经替换为占位符，部署前必须在受控环境中通过环境变量或私有配置补齐。

## 1. 处理链路

```text
机器人 ROS2 话题
    │
    ▼
robot/recorder                 本地录制、校验、磁盘保护、网页控制
    │  LOCAL_READY + raw/bag
    ▼
transfer/                       MinIO/CPFS 回传、签名回执、清理保护
    │
    ├──────────────► replay/    时间轴索引、只读回放、视频和话题浏览
    │
    └──────────────► qc/       全量检查、人工 TAG、任务分段、转换队列
                                  │
                                  ▼
                            conversion/  Episode/InternNav 导出
```

原始录制完成后保持只读。只有在上传完成、平台独立校验回执有效且清理策略允许时才删除机器人本地原包。当前线上原始数据最终进入 OSS，部分代码/状态沿用 CPFS 回执命名；仓库中的旧接收器不能直接替代线上 OSS 接收服务。

## 2. 目录说明

- `robot/recorder/`：网页录制器、ROS2 话题选择、MCAP/sqlite3 封包、磁盘保护、录制状态和机器人配置模板。
- `robot/navigation_client/`：真实机器人导航客户端、Web teleop、局部目标过滤、MPC、轨迹和相机对齐工具。该目录依赖 ROS2/Nav2，不能在普通开发机直接启动。
- `conversion/`：MCAP 到 Episode/InternNav 的转换、同步、深度预览、TF/传感器校验和目标类别定义。
- `transfer/`：机器人回传、MinIO/CPFS 接收、校验回执、失败重试和迁移救援工具。迁移工具只用于历史恢复，不要与生产接收 worker 重复启动。
- `replay/`：时间轴索引和回放服务；`replay/static/` 是回放和质检页面共用的静态资源。
- `services/qc/` 包含当前质检平台的工作台、API、转换、发布、回放和统计服务。修改平台功能请从这里开始。
- `qc/` 保存早期质检归档。与之配套的旧版回放资源和转换工具位于 `replay/` 和 `conversion/`。
- `ops/`：部署、服务状态、验收和诊断脚本。正式机器上使用前先运行只读检查。
- `docs/`：现有中文 SOP、数据协议、部署说明和转换说明。
- `tests/`：各模块单元测试、HTTP 测试、迁移测试和 recorder 测试。

## 3. 开发机安装

```bash
git clone https://gitlab.x2robot.com/vln-research/real-world-collection/real-world-data-collection.git
cd real-world-data-collection
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

ROS2、Nav2、rosbag2、相机驱动和机器人厂商消息包不通过 pip 安装。机器人端应在厂商 ROS2 容器或系统环境中安装；导航客户端需要与目标机器人匹配的 ROS2 distribution、TF、传感器和底盘接口。

```bash
cp .env.example .env
# 仅在当前 shell 或受控 secret store 中加载，不要提交 .env
set -a; . ./.env; set +a
```

`requirements.txt` 是通用开发依赖集合。生产环境建议按模块使用 `robot/requirements.txt`、`conversion/requirements.txt` 和各服务自己的锁定环境。

## 4. 机器人端录制

新机器推荐使用一键部署：在已有 ROS2/厂商驱动的 Linux 宿主机上运行下面的命令。脚本安装独立录制环境，生成 systemd 服务并启动；不会自动开始录制或控制机器人运动。

```bash
git clone https://gitlab.x2robot.com/vln-research/real-world-collection/real-world-data-collection.git
cd real-world-data-collection
sudo bash scripts/deploy_robot_recorder.sh --robot-id 431 --model ex001 --local-only
```

将 `431` 替换为目标机器唯一 ID；EX002 使用 `--model ex002`。浏览器打开 `http://机器IP:8081/`，默认保存到 `/var/lib/vln-recorder/recordings`。`--local-only` 不启动回传；有平台提供的 MinIO 凭据和 CPFS 回执公钥后可启用自动回传，新机器还需登记平台接收前缀。

安装要求 Linux 宿主机、systemd、Python 3.10+、sudo，以及已有 ROS2/rclpy/rosbag2 MCAP 插件和厂商消息包。先确认数据盘挂载，推荐先指定真实数据目录进行只读预检：

```bash
sudo bash scripts/deploy_robot_recorder.sh \
  --robot-id 431 --model ex001 --output /data/vln-recordings \
  --local-only --check-only
# 通过后去掉 --check-only，安装并启动网页；不会自动开始录制。
```

升级先执行 `git pull --ff-only`，在录制、封包和结果填写全部结束后，用原来完整的部署参数追加 `--restart`。保留机器 ID、输出目录、容器和 ROS 参数；回传模式保留 `--credentials`、`--receipt-public-key`，不要误改为 `--local-only`。升级不删除原始录包。

ROS2 在现有厂商 Docker 容器中时追加 `--container ros2`；容器须使用 host 网络，并以同路径可写 bind mount 挂载安装目录及录制目录。脚本会检查条件，不会创建或重启厂商容器。完整参数、磁盘路径、容器配置、回传接入、更新和现场验收见 [机器端一键部署指南](docs/robot_one_click_deploy_zh.md)。

```bash
sudo vln-recorderctl status
sudo vln-recorderctl logs
sudo vln-recorderctl restart  # 仅在完成录制、封包及结果填写后执行
```

默认流程是：开始前检查磁盘和话题 → 网页中完成任务信息 → 开始/停止录制 → 关闭 rosbag2 → 校验 MCAP 结尾和消息数量 → 原子写入 `LOCAL_READY` → worker 排队回传。`VLN_DISK_ONLY=1` 可让录制准入只依据本地磁盘余量，不因回传积压阻塞录制；启用前要确认本地容量和人工回传策略。

典型包结构：

```text
<recordings>/<robot>/<YYYY-MM-DD>/<run>/
├── episode.json
├── events.jsonl
├── recording_command.json
├── raw/bag/*.mcap 或 *.db3
├── LOCAL_READY
└── return_status.json
```

### DAgger 录制规则

选择 DAgger 后，必须选择一项接管原因才能开始；网页和服务端同时校验：

1. 即将碰撞：`imminent_collision`
2. 偏航：`heading_deviation`
3. 轨迹不合理（类似 S 型）：`unreasonable_trajectory`
4. 脱困（已发生碰撞）：`collision_recovery`

原因写入 `episode.json`，普通任务不要求该字段。导航任务描述与 DAgger 原因分开填写。

**DAgger 默认只保留在机器人本地，不自动回传。** 即使普通任务已启用自动回传也遵循此规则；`--local-only` 则表示所有任务都不启动回传。worker 标记 `local_only`，网页显示本地保留。保留数据不计入自动回传积压，但仍占用实际空间，低空间与挂载保护继续生效。

部署根目录的 `return_policy.json` 保存生效时间、输出根目录、历史例外及 `manual_release_sessions`。升级保留原策略；不能通过刷新生效时间释放旧数据。需要回传指定录制时，把其相对输出目录的路径（如 `431/2026-11-16/dagger_...`）加入 `manual_release_sessions`，worker 下一轮读取，无需重启录制器。具体命令见部署指南。不要改原始数据、删除状态文件或伪造回执来放行。

新机验收：网页机器 ID/数据盘/机型正确 → 话题校验通过 → DAgger 未选原因不能开始 → 现场录制短包并正常停止 → 核对 MCAP、`LOCAL_READY` 和 `episode.json` 原因 → 检查本地保留/指定放行 → 确认平台可见并完成样例转换。软件测试不能代替现场相机同步和 TF 质量验收。

## 5. 回传与存储

回传 worker 需要 MinIO/CPFS 凭据，但凭据只允许来自环境变量、受限文件或 secret store：

```bash
export MINIO_ENDPOINT="<minio-host>:<port>"
export MINIO_ACCESS_KEY="<access-key>"
export MINIO_SECRET_KEY="<secret-key>"
export MINIO_BUCKET="<bucket>"
export MINIO_PREFIX="vln-recordings"
python transfer/robot_return_worker.py --help
```

不要把账号、密码、私钥、签名回执密钥或机器人 SSH 密码写入代码、命令行历史、网页、日志和 Git。签名回执的私钥只通过 `--receipt-private-key` 指向权限为 600 的私有文件；公钥通过独立配置分发。

生产接收器必须按机器人前缀隔离，并且同一个前缀只能有一个 worker。迁移目录下的救援脚本需要人工确认源目录、目标目录和校验状态后才能加 `--apply`；默认只读。

当前线上原始录包布局（bucket 和机器登记由平台配置）：

```text
oss://<bucket>/VLN_RealData/
├── vln-recordings-ex001/raw/<robot_id>/<日期>/<录制ID>/
├── vln-recordings-ex002/raw/<robot_id>/<日期>/<录制ID>/
├── dagger-ex001/raw/<robot_id>/<日期>/<录制ID>/
└── dagger-ex002/raw/<robot_id>/<日期>/<录制ID>/
```

MCAP 位于每条录制的 `raw/bag/`。转换后的导航 Episode 和操作类 behaviour-skill 使用平台配置的 CPFS 输出目录。**只部署机器端不会自动登记服务端接收和质检来源**；新 ID 需配置接收前缀、OSS 目标、签名公钥和质检发现。上传成功不等于质检可见或允许删除原包。

## 6. 回放服务

回放服务默认只监听本机，前置共享网关应单独部署并保持只读：

```bash
export VLN_RECORDINGS_ROOT="<verified-recordings-root>"
python replay/replay_server.py \
  --host "${VLN_REPLAY_HOST:-127.0.0.1}" \
  --port "${VLN_REPLAY_PORT:-8093}" \
  --root "$VLN_RECORDINGS_ROOT" \
  --static replay/static
```

大量录制应先建立独立时间轴索引，索引目录不能写回原始录制目录。浏览器端使用 `replay/static/timeline.html` 或 `replay/static/index.html`，原始 MCAP 保持只读。

## 7. 质检与转换服务

在 Linux 服务主机准备录制目录和私有配置文件后，从仓库根目录安装用户级服务。

```bash
bash scripts/deploy_qc_platform.sh "$HOME/.config/vln-qc/qc.env"
systemctl --user status vln-qc@web vln-qc@worker
```

配置模板、单进程调试、接入录制目录、OSS 发布、测试与升级见[质检平台服务指南](services/qc/README.md)。

质检流程：平台发现已校验的录制 → 自动全量检查 → 质检员填写导航任务和必填 TAG → 全量检查通过后确认 → worker 转换任务段 → 输出 Episode/InternNav 并更新只读索引。录制时间、任务 ID 和原始文件不因标题或导出批次改变。

ObjectNav 的目标点击和世界坐标计算依赖同帧 RGB、深度、标定和 odom/TF；任一条件不可靠时必须保留失败原因，不能猜测坐标。

## 8. 测试与静态检查

```bash
python -m unittest discover -s tests -p 'test_*.py' -v
python -m unittest discover -s tests -p 'test_robot_deploy*.py' -v
python -m unittest discover -s tests -p 'test_dagger_return_policy.py' -v
python -m unittest discover -s robot/recorder/tests -v
python -m compileall robot conversion transfer replay qc
```

需要 ROS2、真实相机或 CPFS 的测试必须在对应机器上执行；普通开发机只运行不依赖硬件和网络的单元测试。任何真实录制测试都要使用临时目录和明确的模拟数据，禁止对生产录制目录运行清理脚本。

## 9. 部署原则

1. 先在临时路径解压并运行只读 preflight，再复制到服务目录。
2. 机器人录制服务、回传 worker、回放服务、质检服务和转换 worker 使用独立用户、独立日志和独立状态目录。
3. 变更前记录进程命令行、代码版本、配置摘要和队列状态；变更时禁止覆盖正在写入的 MCAP。
4. 共享网关只暴露回放/质检 HTTP 端口，原始存储和管理接口不直接公网开放。
5. 数据迁移或清理必须先验证文件哈希、CPFS 回执和当前 worker 身份，再执行删除。
6. 所有生产参数放在私有配置或 secret store；仓库中的 `.env.example` 只能包含占位符。

## 10. 归档边界与来源

本归档合并了当前 `vln_realworld_pipeline_20260918` 的采集、回传、回放、质检和转换源码，以及 real-robot navigation client 的 `mr43` 工作树快照。旧的 NavArena 源码不复制进来，只保留转换所需的 vendored contract、许可证和 provenance 文件。运行快照、诊断证据、截图、历史部署目录和原始数据均未进入 Git。

`archive_manifest.json` 保留初始归档证据，不作为当前文件完整性清单。后续发布以 Git 提交、部署 bundle 清单和对应测试结果为准。测试在无生产数据的临时目录进行，现场另行完成真实短包验收。
