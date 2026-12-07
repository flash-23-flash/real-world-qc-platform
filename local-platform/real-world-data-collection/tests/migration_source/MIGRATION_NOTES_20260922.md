# 2026-09-22 两条已结束录制的 CPFS 救援迁移

> 后续状态更新：用户已追加授权第三条补传及源清理。第一条已于约 14:46 重新完整验证后完成源回收；第三条约 15:31 完成 CPFS 全量校验和源回收，时间轴回放也已就绪。三条完整副本均在 CPFS，机器人仅保留小型追溯文件。具体结果和审计见 [第三条补传与磁盘释放](THIRD_TRANSFER_RECLAIM_20260922.md)。下文 12:59、13:47 等记录是当时状态，不表示第一条仍待清理；下文原始范围亦不代表后续授权范围。

用户确认目的地：现有开发机 CPFS，不修改机器人分区，不停止 ROS，不处理第三条或后续录制。

## 范围

机器人 `PRIVATE_NETWORK_HOST`，容器 `ex001_turing-localization-1`。
源目录：`/home/robot/flash/recordings_auto/ex001_robot7/2026-09-22/`。

| 录制 | 已核查源文件总大小 | 顺序 |
| --- | ---: | --- |
| `rec_20260922_110742_1575c94d` | 22,758,917,435 字节，7 文件 | 先迁移；无旧导出进程持有数据文件 |
| `realworld_run_20260922_105214_8aa9e716` | 24,526,157,839 字节，84 文件 | 后迁移；旧导出进程仍暂停并持有文件 |

目标父目录：`/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-22/`。
最终子目录沿用原始录制 ID。第三条 `rec_20260922_114527_79abaee5` 不在迁移范围。

## 传输与校验

1. 只读取已结束且具备 `LOCAL_READY` 的白名单录制；核对当前 recorder 会话不等于迁移目标。
2. 计算源文件 SHA-256，保存大小、mtime_ns、inode 和文件清单。
3. 独立迁移进程使用现有 MinIO 凭据，按 16 MiB 分块上传；两路并发、nice 10、ionice 2:7，不在根盘创建临时数据包。
4. 开发机分块下载到 CPFS 临时区，校验块 SHA-256；全量接收后，重新读取 CPFS 文件核对源文件 SHA-256。
5. 只有通过校验的完整副本才能发布迁移完成标记。删除源数据前，还须重新核对会话状态、精确文件清单和打开的文件句柄。

这次迁移保存原始录包及已有派生文件，不等于派生视频已完成，不生成 `_SUCCESS` 或 `CPFS_READY` 假标记。机器人上的原导出 worker 保持用户暂停状态。

## 本次运行标识

- 第二条有效 MinIO 暂存前缀：`vln-recordings/migration-rescue/20260922_864de2b9/rec_20260922_110742_1575c94d`。
- 第二条机器人迁移 PID（启动时）：`670253`；仅辅助识别，操作前必须再次校验进程参数。
- 第二条迁移日志：容器内 `/dev/shm/flash_migration_864de2b9second.log`。这是内存文件系统上的小日志；重启后不保证保留。
- 第一条已排队，第二条上传完成后才开始；启动时 PID `708476`，日志 `/dev/shm/flash_migration_864de2b9first.log`，前缀沿用 `20260922_864de2b9` 并使用第一条录制 ID。
- CPFS 接收进程启动时 PID：第二条 `4013988`、第一条 `4020551`。日志位于开发机 `/opt/vln-data/USERS/flash/vln-pipeline/minio_migration_864de2b9second.log` 和同目录 `minio_migration_864de2b9first.log`。
- 为提高接收速度，已仅替换这两个自建接收进程；当前启动 PID 是第二条 `4066846`、第一条 `4066847`，使用两路下载并复用已校验断点。机器人 uploader 和 ROS 未重启。
- CPFS 不支持本次测试的 `renameat2(RENAME_NOREPLACE)`。接收端因此使用独占创建最终目录、独占硬链接文件、最后发布校验标记的方式；不会覆盖已有最终目录。
- 上传与接收程序不删除源数据；`reclaim_verified_source.py` 是独立、默认只检查的源数据释放工具。

## 试验残留 / 不代表有效副本

- 较慢的 SSH 流式复制已停止，未完成 CPFS 临时目录：`.migration_incoming_rec_20260922_110742_1575c94d_f0a8d3a7`。源数据未删。
- 首次 64 MiB 分块因网络写入超时改为 16 MiB。旧 MinIO 前缀 `vln-recordings/migration-rescue/20260922_6d927fb1/rec_20260922_110742_1575c94d` 未发布传输完成标记。
- 8 MiB 测速对象：`vln-recordings/migration-probes/20260922/3021af2733f649dab3c2cfc246768556.bin`。现有上传凭据拒绝删除，暂留，不参与正常回放索引。

不得依据暂存对象或进度日志单独删除源文件；必须取得 CPFS 最终目录的完整校验结果。

## 自动收尾任务（历史启动记录；当前已保护性停止，勿重复清理）

2026-09-22 12:41 左右，第二条上传约 60%，CPFS 接收约 50%；第一条排队。此时仍未删除源录包，两条均未发布最终副本。

本机后台协调器实际 PID `23184`（启动器 PID `33804`），运行独立代码副本 `rescue_864de2b9/code/finish_rescue_migration.py`。**本机须保持开机联网，后台清理依赖本机到开发机和机器人的 SSH 连接。** 机器人上传、开发机接收本身是独立后台进程。

协调器等待接收端发布完成，然后再次完整读取 CPFS 副本校验。第二条通过检查后释放源数据；第一条先重新校验副本，再通过 pidfd 关闭已暂停的旧导出进程 `186276`（同时核对启动时间、完整参数、父进程和文件句柄），再次校验后才释放源数据。不会给 ROS、当前 recorder 或旧回传 worker 发停止/恢复指令。

- 本机日志：`rescue_864de2b9/controller.log`、`controller.stderr.log`。
- 审计：`second_reclaim.json`、`first_preclose_verification.json`、`first_old_exporter_close.json`、`first_reclaim.json`，按执行进度产生。
- 全部完成标志：日志出现 `both_completed`，并且两份 reclaim 审计均为 `reclaim_complete`。
- 任何副本、源文件、当前会话、进程身份或占用检查失败：停止清理并记录 `manual_review_required`，**不自动重复删除**。
- 原目录保留小的 episode/结果/事件/导出日志（存在时）；移除 `LOCAL_READY` 以避免旧 worker 再处理缺失原包。被释放的录包可从对应 CPFS 完整副本恢复。

旧 worker `70374` 保持用户设置的暂停状态。迁移结束并不自动恢复旧导出链路；这两条数据也不会因迁移标记而被误标成网页回放已就绪。

## tmpfs 临时文件检查与清理

用户追加授权清理可删除的 tmpfs 内容后，实测 `/dev/shm` 为 16 GiB tmpfs、仅占约 220 KiB；录包目录位于根盘 overlay。`/tmp` 是宿主根盘 bind mount，可读取的内容约 7.4 MiB；部分系统服务私有目录无权限，未擅自处理。

仅清理已停用、无打开句柄的 `/dev/shm/flash_migration_6d927fb1second.log`：2,933 字节，分配 4,096 字节。先保存本机 `retired_upload_6d927fb1second.log`，核对 SHA-256 `bc4bc3397d30e255a261b458f343df4614e4a9c430e09f7771354ed3d96ad918` 后再删除。正在使用的迁移日志及 ROS/相机 IPC、锁文件均未动。这次小文件清理不会释放根盘容量。

## 第二条已完成备份与本地回收（2026-09-22 12:59）

- `rec_20260922_110742_1575c94d` 的 7 个文件、22,758,917,435 字节已完整落到上述 CPFS 最终目录；接收端独立读盘校验通过，清理协调器再次全量读取 SHA-256 校验通过。
- 审计文件 `rescue_864de2b9/second_reclaim.json` 为 `reclaim_complete`；`cpfs_reverified/current_reverified` 均为 true，复验文件数和字节数与完整源清单一致。
- 已删除机器人该旧会话内 5 个文件，包括原始 MCAP、bag 元数据、录制日志/命令和 `LOCAL_READY`；逻辑大小 22,758,839,369 字节。仅保留原样的 `episode.json`、`events.jsonl`，数据可从 CPFS 备份恢复。
- 实际根盘可用空间增加 22,751,412,224 字节（约 21.19 GiB）；清理即时从 165,814,272 增至 22,917,226,496 字节。随后只读复查可用 23,641,268,224 字节（约 22.02 GiB，其他进程也可能改变可用量）。
- 再次检查 CPFS 全部文件存在且大小匹配；机器人仅剩上述两份小元数据，其 SHA-256、大小和 mtime 均与迁移清单一致。第三条的 `episode.json` 和 `raw/bag/metadata.yaml` SHA-256 与清理前一致。未向 ROS 或 recorder 发送控制命令；原 worker 仍为用户设置的暂停状态。
- 第一条已开始自动上传，尚未完成备份或源回收；协调器 PID `23184` 继续等待其验证通过。保留本机开机联网，勿重复启动清理。此次数据救援不代表网页回放已就绪。

## 第一条已备份；自动清理保护性中止（2026-09-22 13:45—13:47）

本节更新并覆盖上文 12:59 的等待状态：

- 第一条 84 个源文件、24,526,157,839 字节已发布到 CPFS 最终目录，接收端完整读盘 SHA256 校验通过。
- 13:45，清理协调器的额外复核发现 `CPFS entry changed during open`，按设计记录 `manual_review_required` 并停止。`first_preclose_verification.json` 为失败，`source_cleanup_attempted=false`；**尚未关闭第一条旧导出进程，也未删除第一条机器人源文件。** 当前不是自动继续清理的状态。
- 随后的只读属性复查覆盖 84 个源清单文件和 2 个迁移标记，重复检查 `lstat → open → fstat → lstat` 均一致，无额外文件。属性瞬时差异可能与 CPFS 发布后的缓存有关，但旧错误没有路径/字段细节，不能确定原因，也没有移除严格检查。
- 13:47，使用原验证工具以 `--verify-only` 再次独立完整读取第一条全部文件。`rescue_864de2b9/first_manual_recheck_20260922.json` 结果为 `verified_only`、`cpfs_reverified=true`，84 文件、24,526,157,839 字节全部 SHA256 匹配；`source_cleanup_attempted=false`。
- 第一条源数据仍保留；第二条先前的已校验回收结果不变。没有恢复原回传 worker，没有操作 ROS、第三条或当前录制。不要盲目重启自动删除任务。
- 新的时间轴服务已分别索引两条 CPFS 原包，源包只读，索引写入独立 `/opt/vln-data/USERS/flash/vln-timeline/cache/`。本机另启动 `D:/vln-recordings` 完整副本下载；其进度不等于机器人源数据清理进度，见 `../TIMELINE_REPLAY_20260922.md`。
