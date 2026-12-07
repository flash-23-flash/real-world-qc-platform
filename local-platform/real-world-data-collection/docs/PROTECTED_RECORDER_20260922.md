# 真机录制与自动回传：磁盘保护版

## 当前交付状态（2026-09-22）

代码和界面已安装到机器人，开发机 CPFS 同步服务已重启并恢复 idle。**机器人旧录制网页进程尚未重启：自动切换操作被当前执行策略拦截，旧进程 PID 70166 仍在运行，旧回传 worker 70374 仍暂停。新磁盘保护尚未在该旧进程生效。**

未启动新的真实录制，也未完成新版真实链路端到端验收；下列功能通过的是隔离测试与 Linux 原生文件系统测试。不要把新静态页面可见当成后台升级成功。

## 策略

| 项目 | 默认值或行为 |
| --- | --- |
| 保留空间目标 | 20 GB，按十进制 1 GB = 1,000,000,000 字节 |
| 提前停止 | 剩余空间约 22 GB 时安全结束本次 rosbag；另预测未来 30 秒写入量，可能更早收尾 |
| 允许开始/恢复 | 可用空间至少 25 GB；若已触发容量保护，必须等待触发时积压的录制完成 CPFS 校验和源清理 |
| 本地积压上限 | 未清理原始数据合计 50 GB；包含正在录制的原始数据，接近上限会提前收尾 |
| 单条大小 | 默认不单独限制，可配置 `max_session_gb`；不会为凑容量自动拆成多个任务 |
| 检查频率 | 磁盘和当前包大小每秒检查；历史状态有短时缓存 |
| 自动恢复 | 只解除开始限制，不自动开始下一条录制 |

20 GB 是安全保留目标，不是文件系统配额。其他程序突发写盘、异常 I/O 或关包超时仍可能影响剩余空间，22 GB 缓冲和速率预测用于降低风险；不能承诺任何并发负载下绝不突破保留线。

## 数据如何回流

机器人原始录包 → MinIO → 开发机 CPFS 全文件 SHA256 校验 → 开发机签名回执 → 机器人验证回执并复核源文件 → 精确清理已备份的原始/派生大文件。

- 不再在机器人上先生成视频、深度预览或 tar，避免原始包与派生数据重复占盘。
- 上传使用流式、单并发分片；已完成对象支持按文件检查后跳过，未完成的大对象可能重新上传，不宣称跨重启分片级续传。
- MinIO 上传 100% 不等于 CPFS 备份完成。只有绑定机器人、记录 ID、manifest SHA256、文件数和字节数的 Ed25519 校验回执可以授权清理。私钥只在开发机，机器人固定公钥。
- 删除前再次完整读取机器人源文件核验 SHA256，并核对文件身份、录制关闭状态、会话锁和路径。仅删除签名清单中的 `raw/derived` 文件；保留任务元数据、控制/录制日志、manifest、回执和清理审计。
- 清理前持久化逐文件意图，可在中断后恢复；文件变化、回执冲突或路径异常进入人工复核，不盲目删除。
- CPFS 回放索引在开发机生成，和机器人清理分离。默认 MCAP 可在本机时间轴页面回放；SQLite 可回传备份，但当前时间轴读取器只支持 MCAP，SQLite 预览需要额外适配。
- 新 worker 只接收 `return_contract=vln-raw-first-1` 的已关闭记录，不自动接管旧的失败/中断记录。不要恢复已暂停的旧版 worker。

## 数采人员操作

1. 打开机器人端 `http://127.0.0.1:8081/`，填写本次真实任务指令，点击“校验”。可选控制话题暂时无消息不一定阻止校验。
2. 点击“开始录制”。部署配置为录制全部 ROS 话题（`ros2 bag record -a`），页面每秒显示本段原始数据大小、时长、写入速度和磁盘空间。
3. 结束前选择任务结果：成功、失败、部分完成或无法判定；非成功必须填写说明。点击“完成录制”。不再要求逐步“完成本步”。
4. 在历史记录中查看“上传中 → 等待/进行 CPFS 校验 → 已备份并清理”。失败时显示重试或人工复核，不把文件数当字节进度。
5. 若容量保护自动结束录制，先补填任务结果并点击“完成录制”。没有结果时不提交自动回传，不能先开始下一条；数据在本地保留。
6. 已回传的 MCAP 可通过本机 `http://127.0.0.1:8092/` 时间轴回放（需现有 SSH 隧道及开发机服务运行）。

旧指令已经存成连续问号的，无法恢复原文。新任务输入不沿用这些问号，历史仅显示“原始任务指令已损坏，无法还原”，不伪造任务文本。

## 生效前的安全切换

目前最后一次只读检查确认：旧网页 PID 为 70166、录制 phase 为 done，没有正在进行的录制。自动重启未执行成功。需要在机器人终端完成旧网页服务的正常退出，然后重新打开 `record`；**不要停止 ROS 容器、导航进程或恢复旧 worker。**

在无人同时启动新录制时，先确认身份和状态：

```bash
docker exec ex001_turing-localization-1 ps -p 70166 -o pid,args
curl -s --max-time 5 http://127.0.0.1:8081/api/status
```

仅当 PID 70166 仍为 `/home/robot/flash/auto_pipeline/recorder_integrated/scripts/web_recorder.py`，且 `phase` 为 `done` 或 `idle` 时，手动执行：

```bash
docker exec ex001_turing-localization-1 bash -lc 'kill -TERM 70166'
```

等待约 25 秒，让旧网页正常关闭其暂停的回传子进程，然后执行：

```bash
bash /home/robot/flash/record
curl -s --max-time 5 http://127.0.0.1:8081/api/status
```

新响应应包含 `disk`、`recording` 字段，且 `disk.reserve_bytes=20000000000`，回传 worker 正常运行。浏览器强制刷新。如果 PID 已变化或存在录制/校验/收尾操作，不要照抄旧 PID，先重新检查。

下一步再做一条明确标记为管线自检的短录制，实测 CPFS 回执、机器人 `cleanup.json`、网页历史和时间轴回放全部完成；不能拿单元测试代替这个验收。

## 代码、配置和恢复位置

本机源码目录：`C:/Users/admin/Desktop/lzq/artifacts/vln_realworld_pipeline_20260918/`。

| 文件 | 用途 |
| --- | --- |
| `recorder_integrated/scripts/web_recorder.py` | 三步录制 API、结果冻结、自动安全停止 |
| `recorder_integrated/scripts/recorder_storage.py` | 容量保护、实时大小、历史统计 |
| `recorder_integrated/scripts/recorder_runtime.py` | 会话锁、关包检查、回传进程管理 |
| `recorder_integrated/static/index.html`、`recorder.css`、`recorder.js` | 新录制页面 |
| `robot_return_worker.py`、`robot_archive_safety.py`、`robot_verified_cleanup.py` | 原始数据上传、回执验证、可恢复清理 |
| `cpfs_receipt.py`、`publish_cpfs_receipt.py` | 签名校验回执协议及 CPFS 签发 |
| `sync_cpfs_session.py`、`cpfs_pipeline_worker.py` | 开发机同步、全量校验、MCAP 索引 |
| `robot_profile.example.json`、`robot_profile.py`、`start_record_auto.py` | 各机型配置与统一启动 |
| `deploy_protected_recorder.py`、`policy_rollout_20260922/` | 可回退安装和版本审计 |

机器人配置：`/home/robot/flash/auto_pipeline/robot_profile.json`，`storage_policy` 中可调整容量阈值。后台上传解释器改用独立环境 `/home/robot/flash/migration_venv_3eff4a5070/bin/python`，没有修改 ROS 的系统 Python。

原始包：`/home/robot/flash/recordings_auto/<robot_id>/<date>/<run_id>/`。
CPFS：`/opt/vln-data/USERS/flash/vln-recordings/raw/<robot_id>/<date>/<run_id>/`。
已删除的大文件从相应 CPFS 目录恢复，不应从 MinIO 上传进度猜测是否已备份。

回退代码备份：机器人 `/home/robot/flash/policy_backups/protected_20260922_a066b4b0/` 为本次修改前版本；`protected_20260922_1a4c6680/` 为最后修正前版本。开发机原代码备份 `/opt/vln-data/USERS/flash/vln-pipeline/policy_backups/protected_20260922_421159df/`。不要在录制或上传时直接覆盖运行环境。

此前三条手工救援的清理状态由 `import_manual_cleanup_history.py` 依据 CPFS 清单、清理审计和机器人留存文件 SHA256 导入历史；没有删除新数据，也没有伪造新自动回执。

## 已做验证

- 开发机 Linux：72 项传输/签名/CPFS/恢复测试通过；最后增加的对象丢失恢复，在机器人 Linux 的 37 项原生回传测试中全部通过（包含之前的重叠测试）。
- 机器人 Linux：56 项录制与磁盘保护隔离测试通过；操作的是临时文件和模拟录包进程，不是实际 ROS 录制。
- 浏览器：17 项隔离测试通过，包括中文输入、无步骤门槛、必填结果、低空间禁止开始、实时大小、真实字节进度、断连和移动布局。预览图 `recorder_integrated/tests/ui_protected_preview/recorder_desktop.png` 使用测试数据。
- CPFS 同步进程已更新为 PID 620218，旧回放服务未重启；机器人仍待上述人工切换及真实短录制验收。
