# Windows 本机部署

在 Windows x64 电脑上，可以直接运行工作台、回放、数据看板、索引器和转换 worker。首次验证使用仓库内的合成 MCAP；之后可以把同一套程序指向自己的录制目录。以下 PowerShell 命令均从仓库根目录执行。

## 首次打开

1. 克隆仓库，或从 GitHub 的 **Code → Download ZIP** 下载并完整解压。选一个当前账号可写的目录。
2. 准备 **uv** 或 **64 位 CPython 3.10**。已有其中之一可以继续。新电脑可在 PowerShell 运行 `winget install --id=astral-sh.uv -e`，完成后重新打开终端并用 `uv --version` 验证。[uv 官方安装说明](https://docs.astral.sh/uv/getting-started/installation/#winget)
3. 双击根目录的 **打开质检平台.cmd**。第一次会先建立 `local-platform/.venv-qc/`，安装项目固定版本的直接依赖，再启动服务并打开浏览器。首次安装需要能访问 Python 软件源，uv 在缺少 3.10 解释器时还需下载 Python。

若想在命令行中单独确认安装与启动，执行以下两条命令。第二条保留后台服务，并把网页地址打印在终端。

```powershell
.\安装质检平台.cmd
.\打开质检平台.cmd --no-browser
```

| 入口 | 默认本机网址 | 可验证的内容 |
| --- | --- | --- |
| 工作台 | <http://127.0.0.1:43194/> | 选择 `session`，展开质检表单并查看自动检查和标注状态 |
| 样例回放 | <http://127.0.0.1:43194/timeline.html?session=session> | 首轮索引就绪后，拖到 3 秒，检查相机帧与位姿 |
| 数据看板 | <http://127.0.0.1:43195/> | 默认样例有 1 条录制 |
| API 健康 | <http://127.0.0.1:8097/api/timeline/health> | `ok` 和 `qc_enabled` 为真，`root` 指向当前录制根目录 |

工作台和看板仅绑定本机回环地址。关闭浏览器后服务继续运行。再次双击打开脚本会复用同一份仓库已启动的服务。重启电脑后再双击即可使用。

## 改用自己的录制、状态盘和端口

先保存浏览器中的草稿，停止本仓库的服务。首次配置时将示例复制成自己的 JSON。

```powershell
.\停止质检平台.cmd
Copy-Item .\local-platform\qc.config.example.json .\local-platform\qc.config.json
notepad .\local-platform\qc.config.json
```

已有 `qc.config.json` 时直接编辑它。使用 UTF-8 编码；JSON 中路径可使用正斜杠。下面的示例将读写数据分到两个目录，并为第二套本机实例选用不同端口。

```json
{
  "VLN_RECORDINGS_ROOT": "D:/robot-data/recordings",
  "VLN_QC_STATE_DIR": "D:/robot-data/quality-state",
  "VLN_QC_EXPORT_DATE": "20261206",
  "VLN_QC_API_PORT": 18097,
  "VLN_QC_WEB_PORT": 43294,
  "VLN_QC_STATS_PORT": 43295
}
```

`VLN_RECORDINGS_ROOT` 必须指向一个现有目录，典型的单条录制位置为 `D:/robot-data/recordings/raw/ex001/2026-12-06/run_001/episode.json`，其 MCAP 位于同一会话的 `raw/bag/` 子目录内。为 `VLN_QC_STATE_DIR` 选择可写目录。录制根与状态、缓存和导出目录需要相互独立。占用同一数据库或输出目标的实例应错开运行。

保存后执行 `.\打开质检平台.cmd`。使用上例时工作台地址为 <http://127.0.0.1:43294/>，看板为 <http://127.0.0.1:43295/>。检查健康接口的 `root` 和工作台的录制清单，即可确认切换成功。

| 设置 | 含义和默认位置 |
| --- | --- |
| `VLN_RECORDINGS_ROOT` | 只读录制根，默认 `local-platform/sample-recordings/` |
| `VLN_QC_STATE_DIR` | 统一写入根，默认 `local-platform/state/` |
| `VLN_TIMELINE_CACHE` | 可选；默认使用状态根下的 `cache/` 保存时间轴索引 |
| `VLN_QC_ROOT` | 可选；默认使用状态根下的 `quality/` 保存审核、全检和队列数据库 |
| `VLN_ANNOTATIONS_ROOT` | 可选；默认使用状态根下的 `annotations/` 保存时间轴标注 |
| `VLN_EPISODES_ROOT` | 可选；默认在状态根下创建 `episodes/`。显式指定其他路径时，先创建目标目录并确认账号可写 |
| `VLN_QC_EXPORT_DATE` | `YYYYMMDD` 格式的固定导出批次。沿用历史队列时，保持其原有批次 |
| `VLN_QC_API_PORT`、`VLN_QC_WEB_PORT`、`VLN_QC_STATS_PORT` | 选择三个互不相同、可绑定的 TCP 端口。工作台与看板链接随端口配置更新 |
| `VLN_RECORDING_SOURCES_CONFIG`、`VLN_VERIFIED_RELOCATIONS` | 可选；分别指向额外录制来源清单和已验证迁移关系文件 |
| `VLN_QC_ROBOTS_FILE`、`VLN_QC_REGIONAL_STATE` | 可选；分别指向私有机器人台账文件与区域导入状态目录 |

脚本先读取 `local-platform/qc.config.example.json`，再用 `local-platform/qc.config.json` 中的键覆盖默认值。相对路径基于 `local-platform/` 解析。该 Windows 启动器从 JSON 组装服务的 `VLN_*` 环境，修改当前 PowerShell 中的同名变量不会改变桌面配置。更多数据源格式、备份和 Episode 验收步骤见[数据与转换](数据与转换.md)。

## 验证安装

默认配置启动后，可以用下面的命令验证数据链路。若已调整端口，请替换相应变量。首次启动时，索引和清单可能相差一个刷新周期；待状态显示 `ready` 后再核对结果。

```powershell
$web = 'http://127.0.0.1:43194'
$stats = 'http://127.0.0.1:43195'
Invoke-RestMethod "$web/api/timeline/health" | Select-Object ok,qc_enabled,root
(Invoke-RestMethod "$web/api/timeline/sessions").sessions | Select-Object id,status,topics_count,message_count
Invoke-RestMethod "$web/api/timeline/session/info" | Select-Object id,duration_s,message_count
(Invoke-RestMethod "$stats/api/qc/analytics").summary
.\local-platform\.venv-qc\Scripts\python.exe -X utf8 -m unittest discover -s .\local-platform\real-world-data-collection\services\qc\tests -v
```

随包合成录制的 ID 为 `session`，索引有 13 个话题和 524 条消息，回放约 6 秒。服务回归测试会启动独立的临时服务并验证本地回放、队列心跳、网关和统计。

## 停止、更新与排查

- **停止**。双击根目录的 **停止质检平台.cmd**。它向当前仓库启动的角色发送停止请求，索引器和转换 worker 会等正在处理的任务收尾。若 90 秒后提示仍在收尾，待任务完成后再执行一次。
- **修改配置或代码**。先停止，修改后重新打开。运行期间修改配置时，启动器会提示先停服，避免一部分服务继续读取旧数据根。
- **修改依赖**。编辑 `local-platform/real-world-data-collection/services/qc/requirements.txt`，停止服务后重新执行安装脚本并运行回归测试。安装脚本优先使用 uv，缺少 uv 时使用 Python 3.10 的 venv 与 pip。
- **端口占用**。选择其他端口并修改私有配置。可用 `Get-NetTCPConnection -State Listen` 查看本机监听情况。运行多个实例时使用各自的项目目录、独立状态目录和独立端口。
- **服务启动失败**。日志位于 `local-platform/.run/` 中的 `api.log`、`web.log`、`worker.log`、`indexer.log` 和 `analytics.log`。优先检查错误中指出的路径、文件权限和端口。
- **样例可见，自有录制不可见**。检查健康接口显示的录制根、`episode.json` 的层级、MCAP 分包是否齐全、来源清单及当前筛选条件。确认同一录制 ID 只对应一个来源。
- **迁移至新电脑**。允许工具重新创建虚拟环境。需要保留工作进度时，先同步浏览器草稿并停服，再一致备份录制树、状态根和单独配置的目录。按新电脑的实际路径更新 `qc.config.json` 后再启动。
