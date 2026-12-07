# 真机数据质检平台复刻手册

交付基线为 2026-12-06 的 real-world-data-collection，提交 c928d2ad2f66c8de2cba91330e7b8620abc4270c。当前质检服务位于 services/qc/。仓库顶层 qc/、replay/、conversion/ 保留了早期实现。新机启动时使用本手册给出的服务入口。

**使用顺序**　先按第 1～3 节在新电脑运行工作台、看板和样例转换。第 4～7 节说明怎样接入自己的持续采集、做人工质检并发布 Episode。需要看到现网已有的每条任务和历史统计时，再按第 8 节恢复源数据和状态库。

## 1　取得可运行的版本

推荐 Ubuntu 22.04 x86-64、Python 3.10、systemd 用户会话。Windows 电脑可在 Ubuntu 虚拟机安装服务，用浏览器访问转发端口。服务器需要读取录制目录，状态盘须支持 SQLite 锁和原子重命名。首次安装 Python 依赖需要可用的软件源，离线安装方法见第 9 节。

~~~bash
sudo apt-get update
sudo apt-get install -y git curl unzip python3 python3-venv python3-dev build-essential
python3 --version
systemctl --user show-environment >/dev/null
~~~

将交付 ZIP 解压至一个空目录，打开终端并进入该目录。以下所有命令在同一 Bash 会话执行。源码包含仓库原有的采集端、回传工具以及质检服务。样例数据单独打包。

~~~bash
export HANDOFF="$PWD"
mkdir -p "$HOME/vln-qc-demo/src"
tar -xzf "$HANDOFF/platform-source.tar.gz" -C "$HOME/vln-qc-demo/src"
cd "$HOME/vln-qc-demo/src/real-world-data-collection"
~~~

要保留 Git 历史，可用下面的命令代替解开源码包这一步。登录公司 GitLab 后在空目录执行，后续命令均从该仓库根目录运行。

~~~bash
git clone -b feat/qc-platform-service https://gitlab.x2robot.com/vln-research/real-world-collection/real-world-data-collection.git
cd real-world-data-collection
git switch --detach c928d2ad2f66c8de2cba91330e7b8620abc4270c
~~~

## 2　启动可独立使用的工作台

以下初始化适用于新实例。配置使用展开后的绝对路径。升级已有实例时保留原有配置、批次标签和状态。

~~~bash
mkdir -p "$HOME/.config/vln-qc" "$HOME/vln-qc-demo"
tar -xzf "$HANDOFF/synthetic-recording.tar.gz" -C "$HOME/vln-qc-demo"
cat > "$HOME/.config/vln-qc/qc.env" <<EOF
VLN_RECORDINGS_ROOT=$HOME/vln-qc-demo/sample-recordings
VLN_QC_STATE_DIR=$HOME/vln-qc-demo/state
VLN_QC_EXPORT_DATE=20261206
EOF
bash scripts/deploy_qc_platform.sh "$HOME/.config/vln-qc/qc.env"
systemctl --user is-active vln-qc@{api,web,worker,indexer,analytics}
~~~

五行均应显示 active。安装器创建 .venv-qc 虚拟环境、安装 services/qc/requirements.txt 并生成用户服务模板 vln-qc@.service。需要在服务账号退出后持续运行时，请管理员为该账号启用 systemd user lingering。

| 进程 | 默认访问地址与用途 |
| --- | --- |
| api | 127.0.0.1:8097。发现录制、读取 MCAP、自动全检、保存审核结果、维护队列和统计 |
| web | http://127.0.0.1:43194/ 。质检工作台及同源 API 网关 |
| indexer | 定期发现缺少索引的已结束录制，将时间轴索引写入独立缓存 |
| worker | 从 SQLite 队列领取有效任务，转换、校验并登记结果，写入 conversion_status.json 心跳 |
| analytics | http://127.0.0.1:43195/ 。数据看板、统计快照和空闲时段登记 |
| 可选 catalog、pointnav | 维护 OSS 就绪清单、处理已发布的 PointNav 标签。按第 7 节按需启用 |

服务运行在远程 Linux 主机时，在看页面的电脑执行下列命令，再打开上表中的工作台和看板地址。将 user@qc-host 替换成实际 SSH 目标。

~~~bash
ssh -N -L 43194:127.0.0.1:43194 -L 43195:127.0.0.1:43195 user@qc-host
~~~

多人使用时，可接入团队已有的访问控制、TLS 和反向代理。配置 VLN_QC_WEB_URL、VLN_QC_ANALYTICS_URL、VLN_QC_ALLOW_NETS、VLN_QC_ALLOW_HOSTS；网关接受的附加主机名格式为“主机名:端口”。对照 gateway/qc_priority_proxy.py 的 Host、Origin 和来源网段检查验证一次浏览器保存。默认 API 只监听回环地址。

没有 systemd 的 Linux 开发环境也能调试。从仓库根目录执行下列准备步骤，然后在五个终端载入同一环境，分别以前台方式运行 api、worker、web、analytics、indexer。

~~~bash
python3 -m venv .venv-qc
.venv-qc/bin/python -m pip install -r services/qc/requirements.txt
set -a
. "$HOME/.config/vln-qc/qc.env"
set +a
.venv-qc/bin/python services/qc/run.py api
~~~

## 3　用随包录制验证回放、接口和转换

样例是 6 秒合成 ROS 2 MCAP，含头部与底盘 RGB、深度、腕部相机、标定、里程计及 TF。录制 ID 为 session。在浏览器打开 http://127.0.0.1:43194/?session=session ，等待索引就绪，拖动时间轴并检查画面、话题和轨迹。样例用于验证软件链路，质检报告仍按实际话题出具。

~~~bash
curl -fsS http://127.0.0.1:43194/api/timeline/health
curl -fsS http://127.0.0.1:43194/api/timeline/sessions
curl -fsS http://127.0.0.1:43194/api/timeline/session/info
curl -fsS http://127.0.0.1:43195/api/qc/analytics
.venv-qc/bin/python -m unittest discover -s services/qc/tests -v
~~~

下面将样例转换到新建目录，直接检查 Parquet 文件。正式质检发布需要通过第 5～7 节的人工确认和队列。

~~~bash
DEMO_OUT=$(mktemp -d)
.venv-qc/bin/python services/qc/converter/mcap_to_internnav.py \
  --session "$HOME/vln-qc-demo/sample-recordings/raw/fixture-ex001/2026-01-01/session" \
  --output "$DEMO_OUT/episode" --all-images --parquet
.venv-qc/bin/python - "$DEMO_OUT/episode" <<'PY'
from pathlib import Path
import sys
import pyarrow.parquet as pq
root = Path(sys.argv[1])
t = pq.read_table(root / "data/chunk-000/episode_000000.parquet", columns=["timestamp"])
ts = t.column("timestamp").to_pylist()
assert len(ts) == 31 and ts == sorted(ts)
assert (root / "qc/report.json").is_file()
print("PASS", len(ts), "frames", ts[0], ts[-1])
PY
~~~

本次在 Linux 临时目录用随包源码、样例和已安装依赖运行，3 项服务测试通过。索引结果为 524 条消息、13 个话题，转换得到 31 帧、6 秒、12 米轨迹，时间戳有序。新主机安装耗时取决于软件源与存储速度。

## 4　数据来源、机器人登记与回传接口

| 来源 | 上游交付 | 质检端接入 |
| --- | --- | --- |
| 普通 EX001、EX002 | 录制端 ROS 2 包、episode.json、采集元数据与回传状态 | 已验证的归档目录或只读挂载。按持久机器人 ID、机型、录制日期和 session 发现 |
| DAgger | 原始录制结构，加任务类别、接管原因和事件 | 登记 dagger-ex001 或 dagger-ex002 来源。现场机器人端的放行规则、定时回传与接收器单独交接 |
| 石家庄 | 上游采集任务记录、OSS 原始 MCAP 和批次映射 | 经导入形成 shijiazhuang_ 前缀的录制及区域 import_catalog.json。VLN_QC_REGIONAL_STATE 指向其目录 |
| 其他已登记机器人 | 私有机器人台账、已验证的归档清单 | VLN_QC_ROBOTS_FILE 指向台账，同时挂载能解析到实际 MCAP 的录制来源 |

**目录合同。** 主根目录支持“[raw/]/机器人/日期/录制ID/episode.json”，MCAP 在同级 raw/bag/，所有分包均需可读。与录制一起保留的文件可能包括 events.jsonl、recording_command.json、LOCAL_READY 和回传回执。回放索引和质检结果分别写入独立可写目录。

**机器人到质检。** 机器人录制网页通常在 8081，ROS 2 驱动提供相机、位姿和控制话题。录制器关闭包、检查完整性并标记完成，回传进程按策略上传，接收端验证归档并签发回执，质检端再发现目录或清单。石家庄上游平台的 eps 记录 ID、OSS 对象键、本质检平台的 session ID 应通过导入映射关联。上游 Episode 路径前缀 x2robot-data-sz/x2robot_data/vln 对应原始 MCAP 前缀 x2robot-cloud-sz/vln_data，同批次的其余路径需按实际对象核对。

机器人采集端从 docs/robot_one_click_deploy_zh.md 开始。scripts/deploy_robot_recorder.sh 支持按机器 ID、EX001/EX002、ROS 容器、数据盘部署，首次可使用 --local-only 录制短包。启用持续回传需交接 MinIO 接收前缀、凭据、回执公钥、服务端 OSS 归档路由和质检来源。transfer/ 内的早期 CPFS 接收器有历史机器人白名单。现网 OSS 接收服务、石家庄增量导入任务及 431 的定时回传属于上游部署。若要连同这些入口一起接管，需要从原主机取得实际运行的服务、配置、定时器和现网授权。

**多来源配置。** 在私有 qc.env 中设置 VLN_RECORDING_SOURCES_CONFIG=/实际路径/sources.json。下例的 legacy_root 必须与 VLN_RECORDINGS_ROOT 对应同一真实目录。每个附加路径末两级是 raw/机器人，各来源和缓存分离。保存后重启读取该配置的 API、索引器及 worker。

~~~json
{
  "schema": "vln-recording-sources/1",
  "legacy_root": "/srv/vln/recordings",
  "mounts": [
    {
      "robot": "ex002_demo",
      "path": "/mnt/vln/vln-recordings-ex002/raw/ex002_demo",
      "cache_root": "/var/lib/vln-qc/source-cache/ex002_demo"
    }
  ]
}
~~~

2026-12-06 核对的线上主实例配置了 40 条挂载。部分为 fallback_only，并使用 oss_discovery 中的 mount_root、inventory、completed，配置还有 unavailable_sessions。迁移现网时同步这些清单以及 VLN_VERIFIED_RELOCATIONS 对应的已验证迁移关系。已有 ID 出现在多个位置时，需能唯一返回正确的源包。

**私有机器台账示例。** catalog 为每台机器的实际清单绝对路径。该清单 schema 为 vln-registered-robot-catalog/1，robot_id 与台账一致，sessions 就绪项包含 id、robot_id、source_date（YYYY-MM-DD）和 status=ready。

~~~json
{"robots":[{"robot_id":"ex002_demo","host":"recorder.example","model":"EX002","catalog":"/srv/vln/catalog/ex002_demo.json"}]}
~~~

## 5　质检 UI、标签和统计

1. **找录制。** 左侧按任务状态、录制日期、指令、机器人或 ID 筛选。依次可见待标注、待人工确认、检查中、未通过、质检完成、等待转换、转换中、已转换和转换失败等状态。展开异常详情查看具体原因。
2. **看画面。** 同一游标同步 RGB、深度、位姿和事件。可拖动、步进、变速、选话题，检查各话题的取样时间差。EX002 默认头部 RGB、头部深度、左腕、右腕；EX001 采用其对应的相机布局。查看停止片段、接管标记时需同时查看证据。
3. **看自动检查。** 全检核对源文件、MCAP 边界、录制完成状态、话题与时序等。动态 TF 日志时间逆序容差为 1 毫秒，重复时间戳有独立检查。整条录制轨迹预检和任务段轨迹标签分别计算，读取实际位姿并复用索引与缓存。读取未完成时可查看诊断、等待或重试。
4. **按任务段标注。** 填类型、指令、导航起止，适用时补充操作段、ObjectNav 目标或目标像素。可用当前游标取时间。轨迹长度、形状和转弯程度由有效轨迹生成。填写人工标签与标注员，保存草稿后核对服务端版本。
5. **确认或退回。** 人工确认绑定质检文档版本与全检报告版本。退回时记录原因。确认后可能进入队列，也可能因质量或尚无对应转换器而暂缓，查看单条工作流的具体说明。

**共用标签。** 14 个维度为 scene_asset、task_type、robot_type、platform_source、data_quality、real_data_type、static_obstacle、dynamic_obstacle、trajectory_type、path_length_bucket、turn_severity、is_narrow_corridor、3d_obstacle、目标类型。场景支持多个场所。静态障碍布置记录物体及数量，动态交互按对象、模式和时段记录。当前人工表单保留数据质量，已移除“质量原因、质量证据、训练准入”三个输入项，历史准入记录仍会参与相应门槛判断。

**质检细标签。** 还有遇见的动静态障碍数量、光照、亮度、跨房间、目标遮挡等。障碍物字段 difficult_obstacles 保存多选数组，可跨组选择，选“无”时与其余项互斥；有历史值的草稿可回显。

| 大类 | 子类 |
| --- | --- |
| 地面低矮障碍物 | 细小散落物、线缆与扁平物、鞋服与软质物、低矮块状物 |
| 立体 / 异构障碍物 | 细杆与支架、围栏与屏障、立式块状物、植株与不规则物 |
| 悬空障碍物 | 悬挂灯具、悬垂织物、悬吊物件、侧向悬挑物 |
| 家具 | 桌台类、椅凳沙发类、柜架收纳类、床榻卧具类 |
| 其他 | 门体与场地结构、大型家电设备、专用设备与工具、其他已识别物体 |

**统计看板。** 页面包含数据总览、TAG 分析、采集时间轴和录制明细，结合登记机器、区域清单和工作流状态展示 EX001、EX002、石家庄及按日期的采集情况。采集空闲时段使用单独接口登记。对账时对齐时区、录制日期、地区、机型和状态筛选，并分别核对录制条数、任务段数和导出数据集数。

## 6　HTTP 接口和代码入口

以下路径除空闲登记外均可从工作台访问。{id} 使用 sessions 列表返回的录制 ID。表中同一前缀后的多个短名称各代表一个接口。网关允许的完整路由及 HTTP 方法见 gateway/qc_priority_proxy.py、gateway/node2_edge.py、analytics/qc_analytics_gateway.py。

| 方法与路径 | 用途 |
| --- | --- |
| GET /api/timeline/health、/api/timeline/sessions、/api/timeline/qc/profile | 健康、录制清单、表单字段与当前选项 |
| GET /api/timeline/{id}/ 下的 info、snapshot、step、image、trajectory、control-events、videos、video | 话题信息、游标取样、图像、轨迹、控制与视频 |
| GET /api/timeline/{id}/qc/ 下的 document、report、history、versions | 当前文档、报告、历史记录与版本 |
| POST /api/timeline/{id}/qc/scan | JSON 中 mode 取 sampled 或 full。任务受理返回 202 |
| POST /api/timeline/{id}/qc/ 下的 document、report、complete、reject、versions | 草稿、报告复核、人工确认、退回和版本归档 |
| GET /api/qc/workflow、/api/qc/workflow/session/{id}、/api/qc/scans/{id}、/api/qc/jobs/{job_id} | 团队工作流、单条录制、全检和转换任务状态 |
| GET/POST /api/timeline/{id}/annotation，GET /api/timeline/{id}/annotation-history | 时间轴标注和历史。另有 GET /api/timeline/annotations/export、/api/timeline/qc/versions |
| GET /api/qc/analytics，GET/POST /api/qc/idle，POST /api/qc/idle/delete | 统计看板、查询/登记/删除采集空闲记录 |

写入使用同源请求、JSON 和服务器签发的 X-Annotation-Token。草稿正文传 expected_version 和 document。确认还需 report_revision、reviewer、confirm=true。版本取自当前录制的最新响应，工作台自动获取 csrf_token。接口对接者可对照 web/qc_workbench.js 的实际请求；409 时重读版本，403 时核对来源、端口、代理和 token。

| 维护范围 | services/qc/ 下的源文件 |
| --- | --- |
| 页面、回放、相机默认值、表单、协作、看板 | web/qc.html、web/timeline.js、web/qc_workbench.js、web/qc_collaboration.js、web/qc_analytics.* |
| 数据接入和机器人清单 | backend/recording_sources.py、oss_session_discovery.py、qc_registered_robot_source.py、qc_region_stats.py |
| API、审核字段、存储和统计 | backend/qc_team_server.py、qc_store.py、shared_tags.py、qc_dashboard_stats.py |
| 时间轴、视频、位姿与预热 | backend/timeline_index.py、timeline_server.py、replay_h26x.py、trajectory_precheck.py、maintenance/warm_indexes.py |
| 全检、审批、队列、转换和发布 | backend/qc_scan.py、qc_workflow.py、qc_conversion_worker.py、converter/mcap_to_internnav.py、publication/ |

## 7　转换、OSS 与可选服务

**从确认到 Episode。** complete 结合源录制、文档和报告版本判断是否可以转换。丢弃、质量待定、瑕疵样本缺少适用的准入依据时会记入暂缓原因。表单可以记录 InstructionsFollow 和 LocoManipulation，当前共享标签流程使用 PointNav 和 ObjectNav 的 Episode 转换器。

工作流将源引用、审核版本、转换配置和转换器依赖摘要绑定到任务 ID。worker 检查输出可写，领取任务并维护租约，将审核通过的时间窗送入转换器。转换器选帧、同步图像和里程计、读取 TF 与相机标定、计算参考轨迹。默认工作流采样 5 Hz、最短 5 秒、同步容差 100 毫秒，常规最短轨迹 1 米，ObjectNav 有独立策略。实际任务以载荷参数为准。

转换先写暂存目录，通过校验后发布。核对 data/chunk-000/episode_000000.parquet 的时间戳、帧数与列，meta/info.json、meta/episodes.jsonl、meta/tasks.jsonl、meta/reference_paths.parquet、适用时的 meta/camera_poses.parquet，以及图像、深度和 qc/report.json。发布后的 qc_export.json、manifest 和就绪清单用于关联审核版本和任务段。手工运行转换器会验证格式；整条工作流验收须另用完整的测试实录走一遍“保存草稿 → 确认 → 队列 → 已转换 → 打开产物”。

| 数据类型 | VLN_RealData 下原始录制根 | 对应的质检后 OSS 产物根 |
| --- | --- | --- |
| EX001 普通 | vln-recordings-ex001 | vln-episodes-ex001 |
| EX002 普通 | vln-recordings-ex002 | vln-episodes-ex002 |
| EX001 DAgger | dagger-ex001 | dagger-vln-episodes-ex001 |
| EX002 DAgger（代码支持） | dagger-ex002 | dagger-vln-episodes-ex002 |

路由依据包括机器人 ID、源目录和采集任务属性。OSS 子目录按“任务类型/YYYYMM/YYYYMMDD/数据集目录”保存，年月日来自实际录制日期。队列的 VLN_QC_EXPORT_DATE 是固定批次标签，现网主实例使用 20261007，迁移要沿用原值。类别根的 ready_after_cutover.json 由已提交的工作流快照生成。本地模式默认产物位于状态目录的 episodes/。

**在另一套 OSS 环境启用发布。** 先取得该环境的挂载和服务账号授权，把下面配置写入私有 qc.env。让 SDK 的 bucket/prefix 与文件系统挂载对应同一个对象命名空间，首次测试选用独立前缀。保留第 2 节设置的固定批次。

~~~ini
VLN_QC_OSS_PUBLICATION=1
VLN_QC_OSS_ROOT=/mnt/example/VLN_RealData
VLN_QC_OSS_PREFIX=VLN_RealData
VLN_QC_OSS_CREDENTIALS_FILE=/etc/vln-qc/oss.json
VLN_QC_PUBLISH_WORK=/var/lib/vln-qc/publication
~~~

私有 OSS JSON 包含 endpoint、bucket、access_key_id、access_key_secret，临时凭据另加 security_token。服务账号需能写发布工作区。待当前转换完成后，重启 API、worker 并启用清单服务。

~~~bash
systemctl --user restart vln-qc@api vln-qc@worker
systemctl --user enable --now vln-qc@catalog
journalctl --user -u vln-qc@catalog -n 30 --no-pager
~~~

有 PointNav 自动标注需求且已有就绪清单时，执行 systemctl --user enable --now vln-qc@pointnav。其状态目录由 VLN_QC_POINTNAV_STATE 指定。独立只读回放使用 backend/timeline_server.py 和 web/replay/，运行方法见 services/qc/maintenance/README.md。跨主机分担回放见 services/qc/gateway/replica/README.md，内含源端、隧道、令牌、缓存及独立进程配置。可选副本代码取自有部署回执的历史版本。

## 8　还原历史任务、队列与统计

| 从原环境交接的内容 | 恢复要求 |
| --- | --- |
| 服务启动参数、私有配置、挂载、代理与访问授权 | 老部署可能使用多个启动脚本。将实际 --root、--cache、--qc-root、--annotations-root、--output-root、--export-date 映射到新服务 |
| 原始录制文件树、备用来源、机器人登记、迁移和区域导入清单 | 同一 ID 必须仍能解析到同一录制及分包。沿用绝对路径或已有的验证映射，石家庄记录另需 import_catalog.json |
| VLN_QC_ROOT 下完整状态 | 含 qc.sqlite3、workflow.sqlite3、scan_jobs.sqlite3 和附属文件，分别涉及人工质检、转换队列、扫描任务 |
| VLN_ANNOTATIONS_ROOT、VLN_TIMELINE_CACHE、各挂载缓存 | 恢复时间轴标注与已有索引。索引可重建，大批量重建会影响首次回放延迟 |
| 看板空闲登记、机器人目录、PointNav 状态、发布工作区 | 用于复现机器和日期统计、后处理进度及已发布清单 |
| 历史 Episode、OSS 各类别清单和审计 manifest | 抽样打开数据库引用的实际产物。数据库成功状态与对象可读性都需验证 |
| 浏览器尚未同步的草稿 | 在原浏览器先完成草稿同步并核对版本；仅保存在浏览器中的修改需单独处理 |

**切换步骤。** 先在新机独立目录完成第 3 节。记录旧实例中同一日期、机型和区域的录制数、队列各状态计数、一条已转换任务的 ID、文档版本、manifest 和实际路径。安排暂停写入，等正在转换的任务结束后停止会写入这些目录的进程。从同一时间点做存储快照或完整备份，包含 SQLite 的附属文件。先在独立状态目录恢复，保持权限，核对配置与挂载的绝对路径。复用生产队列及发布目标时只运行一个活动写入实例。

端口与每个目录都可独立覆盖。原实例的 --cache 对应 VLN_TIMELINE_CACHE，--qc-root 对应 VLN_QC_ROOT，--annotations-root 对应 VLN_ANNOTATIONS_ROOT，--output-root 对应 VLN_EPISODES_ROOT。显式指定的 Episode 目标须已存在且可写。新建实例默认在 VLN_QC_STATE_DIR 下依次使用 cache、quality、annotations、episodes。需要保留多台机器的只读镜像供开发时，挂载原始录制的只读副本，恢复状态库的独立副本，并给输出、OSS 发布与队列分配独立目标。

**验收与回退。** 各抽一条 EX001、EX002、DAgger、石家庄记录，核对画面、轨迹、报告、标签历史和录制日期。核对上述计数、转换目标和一份真实 Parquet。用专用测试录制走完草稿、同源确认、队列和发布后再切换共享入口。需要回退时先停止新写入，保全切换后新增的人工记录，再恢复兼容版本及状态快照。

## 9　按症状定位

| 现象 | 先看什么 | 接着查什么 |
| --- | --- | --- |
| 新录制不可见、统计偏少 | sessions 中有无该 ID | 挂载、episode.json、分包权限、登记和区域清单、日期及筛选条件 |
| 能点开但没有画面、轨迹长期等待 | info、整条轨迹诊断、全检报告、索引器日志 | 原包可读性、缓存空间、索引身份、有效位姿话题和录制区间 |
| 无法保存或确认 | HTTP 状态、文档版本和报告版本 | 403 查同源、Host 和 token；409 重读版本；后端不可用查 API 和网关日志 |
| 质检完成却没有 Episode | 单条 workflow、转换任务和 worker 心跳 | 质量/任务类型暂缓、输出可写性、标定与同步报告、转换日志 |
| 产物归错类或没有出现在清单 | 录制任务元数据、原始来源、录制日期 | 路由、OSS SDK 与挂载前缀、qc_export.json、manifest、目录发布服务 |
| 安装依赖慢或失败 | 实际 Python 版本、磁盘和 pip 软件源 | 可在同架构、同 Python 版本的联网 Linux 主机先准备 wheel 再传输 |

~~~bash
# 联网 Linux 环境
python3 -m pip wheel -r services/qc/requirements.txt -w "$HOME/qc-wheels"
# 将整个 qc-wheels 目录传至目标机后
PIP_NO_INDEX=1 PIP_FIND_LINKS="$HOME/qc-wheels" \
  bash scripts/deploy_qc_platform.sh "$HOME/.config/vln-qc/qc.env"
~~~

运行日志可用 journalctl --user -u vln-qc@api -u vln-qc@worker -u vln-qc@indexer -n 100 --no-pager 查看。完整环境变量模板位于 services/qc/.env.example。服务测试在已有 Linux 依赖环境完成，此交付包未附 wheel 或生产备份。先前 119 个历史转换断言中有 3 项在原生产转换器同样失败，涉及辅助 USB 流提前结束、诊断字段增加和错误文案变化。升级时用固定样例、当前校验器和实际产物逐项复核。
