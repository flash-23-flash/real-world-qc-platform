<h1 align="center">真机机器人数据质检平台</h1>
<p align="center"><strong>Real-World Robot Data Quality Workbench</strong></p>
<p align="center"><img src="README.assets/badges.svg" alt="Python 3.10 · ROS 2 MCAP · SQLite · Parquet · Windows / Linux" width="608"></p>
<p align="center">在同一条时间轴上核对多路相机、深度图和机器人位姿，按任务段标注，查看自动全检结果，将审核通过的任务转换为训练用 Episode。</p>
<p align="center"><a href="docs/Windows部署.md">Windows 安装</a> · <a href="docs/数据与转换.md">接入数据与转换</a> · <a href="docs/质检标签维护.md">修改质检 TAG</a> · <a href="local-platform/QC_PLATFORM_REPRODUCE_zh.pdf">原版复刻手册 PDF</a></p>

## 运行效果

| 质检工作台 | 同步回放 | 统计看板 |
|:---:|:---:|:---:|
| [![工作台中的任务列表与共享标签表单](README.assets/workbench.png)](README.assets/workbench.png) | [![同步相机画面、时间轴与机器人轨迹](README.assets/replay.png)](README.assets/replay.png) | [![样例录制的统计概览](README.assets/analytics.png)](README.assets/analytics.png) |
| 筛选录制、填写标签、保存草稿 | 拖到第 3 秒，核对 4 路 RGB、1 路深度和位姿 | 按机型、日期和审核状态查看录制 |

点击缩略图可查看原图。三张截图均来自随仓库交付的合成录制 `session`。样例用色块检验相机同步，包含 **13 个话题、524 条消息**。按下文命令转换后得到 **31 帧，时间戳 0–6 秒，参考轨迹 12 米**。

## 在 Windows 上第一次打开

1. 在 64 位 Windows 上准备 Git，以及 `uv` 或 64 位 Python 3.10。首次安装依赖需要能访问 Python 软件源。私有仓库的协作者需先接受 GitHub 邀请。
2. 克隆仓库并启动。在 PowerShell 中运行以下命令，也可以在解压的仓库根目录双击 **打开质检平台.cmd**。

   ```powershell
   git clone https://github.com/flash-23-flash/real-world-qc-platform.git
   cd real-world-qc-platform
   .\打开质检平台.cmd
   ```

3. 首次启动会建立仓库专用虚拟环境、安装依赖、启动 5 个服务并打开浏览器。选择 `session`，等待索引就绪，然后将时间轴拖到第 3 秒。重启电脑后再次双击同一文件即可。需要更改配置或关闭后台服务时，运行 `.\停止质检平台.cmd`。

| 本机入口 | 默认地址 |
|---|---|
| 质检工作台 | [打开工作台](http://127.0.0.1:43194/) |
| 样例同步回放 | [打开指定录制](http://127.0.0.1:43194/timeline.html?session=session) |
| 数据看板 | [打开看板](http://127.0.0.1:43195/) |
| 后端健康检查 | [读取健康状态](http://127.0.0.1:8097/api/timeline/health) |

这些链接指向**当前浏览器所在电脑**。每个协作者启动自己克隆的服务后即可使用。安装器、换端口、停服和日志位置见 [Windows 部署说明](docs/Windows部署.md)。

## 在 Linux 上部署

以下命令适用于新的 Ubuntu 22.04 x86-64 服务账号，使用 Python 3.10 和 systemd 用户会话。如果已经克隆项目，直接进入仓库根目录即可。安装器会为当前 Linux 用户创建并启动 `vln-qc@` 服务，已有同名部署的主机请使用独立账号或测试环境。

```bash
sudo apt-get update
sudo apt-get install -y git curl python3 python3-venv python3-dev build-essential
python3 --version
systemctl --user show-environment >/dev/null
git clone https://github.com/flash-23-flash/real-world-qc-platform.git
cd real-world-qc-platform

ROOT="$(pwd -P)"
mkdir -p "$HOME/.config/vln-qc" "$ROOT/local-platform/state"
cat > "$HOME/.config/vln-qc/github-demo.env" <<EOF
VLN_RECORDINGS_ROOT="$ROOT/local-platform/sample-recordings"
VLN_QC_STATE_DIR="$ROOT/local-platform/state"
VLN_QC_EXPORT_DATE=20261206
EOF
cd "$ROOT/local-platform/real-world-data-collection"
bash scripts/deploy_qc_platform.sh "$HOME/.config/vln-qc/github-demo.env"
systemctl --user is-active vln-qc@{api,web,worker,indexer,analytics}
```

五行应均为 `active`。工作台和看板使用上表的端口。远程主机可从自己的电脑执行 `ssh -N -L 43194:127.0.0.1:43194 -L 43195:127.0.0.1:43195 user@qc-host`，将目标改为实际 SSH 主机。无 systemd 的分进程启动、离线 wheel 安装、可选 OSS 发布和历史数据恢复见 [交付手册](local-platform/QC_PLATFORM_REPRODUCE_zh.md)。

## 把数据路径换成自己的

**Windows** 先停止平台，首次配置时将 `local-platform/qc.config.example.json` 复制为同目录的 `qc.config.json`。下例把原始录制和质检状态分别放到 D 盘的两个目录。

```json
{
  "VLN_RECORDINGS_ROOT": "D:/robot-data/recordings",
  "VLN_QC_STATE_DIR": "D:/robot-data/qc-state",
  "VLN_QC_EXPORT_DATE": "20261206"
}
```

**Linux** 在安装时传入的 `github-demo.env` 中修改同名变量，使用展开后的绝对路径，再重启 `vln-qc@{api,web,worker,indexer,analytics}`。录制目录和状态目录须彼此独立。对已有队列沿用原批次值，`VLN_QC_EXPORT_DATE` 是任务批次标签，录制日期来自录制本身。

平台从原始目录发现录制。以一台机器的一次录制为例，下列结构中 `session-A` 是录制 ID。

```text
recordings/
└── raw/
    └── ex002_demo/
        └── 2026-01-01/
            └── session-A/
                ├── episode.json
                └── raw/bag/
                    └── recording_0.mcap
```

| 想修改什么 | 配置及影响 |
|---|---|
| 原始录制所在盘 | `VLN_RECORDINGS_ROOT` 指向上例的 `recordings`。分包需完整、可读。 |
| 审核、转换队列、索引、时间轴标注 | 默认分别位于 `VLN_QC_STATE_DIR/quality`、`cache`、`annotations`；审核和队列各有独立 SQLite 库。 |
| 转换产物写到哪里 | 默认 `VLN_QC_STATE_DIR/episodes`；可用 `VLN_EPISODES_ROOT` 指向另一个已创建、可写的目录。 |
| 多个机器人各用不同挂载 | `VLN_RECORDING_SOURCES_CONFIG` 指向记录主根、各机器人来源与缓存的私有 JSON。 |

重启后从 `/api/timeline/health` 核对 `root`，再从 `/api/timeline/sessions` 核对实际发现的 ID，最后进页面检查一帧图像。迁移已有平台时，要同时恢复原始录制、人工标注、状态库和历史产物。完整目录合同、多来源示例与转换验收命令见 [数据与转换](docs/数据与转换.md)。

## 如何修改质检 TAG

工作台从 `GET /api/timeline/qc/profile` 读取两份定义。**共用标签**包括场景、机型、任务类型、数据质量等 14 个维度。**任务段细标签**包括光照、亮度、困难障碍物、跨房间等。一次改动要同时考虑页面选项、服务端保存与转换时读到的值。

| 示例需求 | 从哪里改 | 怎样验证 |
|---|---|---|
| 在“家具”下增加一个可多选的障碍物 | 在 `backend/qc_store.py` 的 `OBSTACLE_GROUPS` 中增加唯一键、中文显示名和示例。该定义生成分组和选项。 | 刷新页面，跨组选中两个障碍，保存草稿并重新打开，再检查“无”的互斥行为。 |
| 给“光照”增加一个选项 | 在同一文件同时更新 `LIGHTING` 和 `ANNOTATION_TAG_SCHEMA` 的 `lighting` 选项；使用稳定的存储键。 | 从 profile 读取新增选项，实际保存一次，重新加载确认键值和显示名。 |
| 增加某一级场景下的二级场景 | 在 `backend/shared_tags.py` 与 `converter/shared_tags.py` 分别更新 `SCENE_TAXONOMY` 的对应条目。 | 在工作台选中新值，核对草稿回显、服务端校验和导出侧词表。 |

表中的源码路径相对于 `local-platform/real-world-data-collection/services/qc/`。新增维度或更改旧键时，还要处理存量草稿、统计和导出字段。[质检标签维护指南](docs/质检标签维护.md) 给出了修改示例、验证命令，以及对历史数据的处理方法。

## 改界面、检查规则或转换逻辑

当前运行服务的代码集中在 [services/qc](local-platform/real-world-data-collection/services/qc/)。源码树顶层的 `qc/`、`replay/`、`conversion/` 保留了较早的实现。修改前先从当前进程入口找到实际调用的文件。

| 你要改的功能 | 当前代码入口（相对于 `services/qc/`） |
|---|---|
| 启动参数、目录和五个服务 | `run.py`；Windows 的首次安装和本机配置位于仓库根目录的命令文件及 `local-platform/start_windows.py` |
| 工作台首页、表单、草稿和人工复核 | `web/qc.html`、`web/qc_platform.js`、`web/qc_workbench.js`、`web/qc_collaboration.js`，样式与 JS 在同一目录 |
| 回放时间轴、默认相机、图像与轨迹 | `web/timeline.js`、`backend/timeline_server.py`、`backend/timeline_index.py` |
| 原始数据发现及机器人登记 | `backend/recording_sources.py`、`backend/qc_registered_robot_source.py` |
| 自动全检及人工审核条件 | `backend/qc_scan.py`、`backend/qc_store.py`、`backend/qc_team_server.py` |
| 队列、转换和发布 | `backend/qc_workflow.py`、`backend/qc_conversion_worker.py`、`converter/mcap_to_internnav.py`、`publication/` |
| 看板页面、统计口径与网关 | `web/qc_analytics.*`、`backend/qc_dashboard_stats.py`、`analytics/qc_analytics_gateway.py` |

建议在开发分支用独立状态目录试改。改 Python 后重启相关服务；改 JS/CSS 后重启网关并在浏览器强制刷新。保存草稿用服务端最新文档版本。并发修改返回 HTTP 409 时，重新读取最新文档再合并。

## 复现结果怎么核对

在仓库根目录运行服务回归测试。测试会另建临时录制、随机本机端口和临时数据库。

```powershell
# Windows PowerShell
.\local-platform\.venv-qc\Scripts\python.exe -m unittest discover -s local-platform/real-world-data-collection/services/qc/tests -v
```

```bash
# Linux，在上面的部署步骤完成之后，从仓库根目录运行
local-platform/real-world-data-collection/.venv-qc/bin/python -m unittest discover -s local-platform/real-world-data-collection/services/qc/tests -v
```

| 检查项 | 随包样例的预期结果 |
|---|---|
| 工作台 `/api/timeline/session/info` | `message_count=524`、13 个话题，索引时间跨度约 6.02 秒 |
| 回放 | 将游标拖到约第 3 秒，图像、位姿和当前取样时间随游标更新 |
| 草稿保存 | 保存后版本递增；重新载入可读回刚填写的内容 |
| 全量检查 | 扫描任务可正常完成。样例的 `episode.json` 缺少 `started_at`，报告的 `metadata` 检查为 `fail`。[样例全检报告](examples/session-full-report.json) |
| 手工转换 | 31 帧、5 Hz、时长 6 秒、参考轨迹 12 米、丢帧 0。用[转换命令](docs/数据与转换.md)生成产物，再运行[验收脚本](examples/verify_sample_episode.py)。 |

要验收“确认 → 入队 → 转换 → 发布”整条业务流程，请使用元数据完整、符合质量门槛的测试实录。随包样例可分别验证全检的失败原因和转换器的输出格式。

## 交付内容

| 目录或文件 | 用途 |
|---|---|
| [local-platform/real-world-data-collection](local-platform/real-world-data-collection/) | 交付的完整源码树，含质检服务、机器人采集端、回传工具、测试和原始文档；当前副本包含 Windows 兼容改动 |
| [local-platform/sample-recordings](local-platform/sample-recordings/) | 一段可直接使用的合成 ROS 2 MCAP 和录制元数据 |
| [原版 Markdown 手册](local-platform/QC_PLATFORM_REPRODUCE_zh.md) · [PDF 手册](local-platform/QC_PLATFORM_REPRODUCE_zh.pdf) | 上游软件基线 `c928d2ad2f66c8de2cba91330e7b8620abc4270c` 的复刻、运营与历史迁移说明 |
| [原始交付 ZIP](handoff/QC-platform-handoff.zip) | 保留最初的源码压缩包、合成录制、双格式手册和 `SHA256SUMS`，可对照本仓库的适配改动 |
| [docs](docs/) · [examples](examples/) · [README.assets](README.assets/) | 本版安装与维护指南、实际报告、产物验收脚本和实机截图 |

平台首次启动会在本机创建数据库、日志、索引和虚拟环境。原生产录制、生产历史审核库和 OSS 授权需由原环境另行交接；默认复现使用随包样例和本地产物目录。
