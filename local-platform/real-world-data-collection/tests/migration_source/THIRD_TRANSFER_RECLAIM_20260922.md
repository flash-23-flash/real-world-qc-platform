# 第三条补传与机器人磁盘释放

## 完成结果（2026-09-22 约 15:31）

- 第三条 7 个文件、**16,965,931,517 字节（约 17.0 GB）**已完整到达 CPFS。接收端全文件 SHA256 读盘验证、清理前独立 dry-run 复验和 apply 前再次全量复验均通过。
- `rescue_followup_20260922/third_reclaim.json` 为 `reclaim_complete`、`cpfs_reverified=true`；协调器已输出 `third_completed`。下面的进程 PID、等待要求仅为历史运行说明，当前迁移已完成。
- 第三条源端清理 5 个精确清单文件，逻辑大小 **16,965,849,043 字节**；保留 `episode.json`、`events.jsonl` 共 **82,474 字节**。机器人三条旧记录现在仅剩 8 个小型追溯文件，共 **249,088 字节**。
- 本次第一条与第三条合计清理 **41,491,918,334 字节（约 41.5 GB）**；第二条此前已清理，不重复计为本次释放。第三条删除前后即时可用空间增加 16,946,659,328 字节；清理后的只读复核显示全盘可用约 **149 GB（139 GiB）**，数值会随其他任务变化。
- 三条完整数据均在上述 CPFS 父目录对应的原 run ID 下，可恢复机器人端删除的数据。没有停止/恢复 ROS 或录制服务；原回传 worker 仍保持暂停。
- 第三条时间轴索引已就绪：**43 个话题、2,338,245 条消息、737.948 秒**。本机通过现有隧道访问 `http://127.0.0.1:8092/`，直接读取 CPFS 回放；这不代表第三条已全量下载到本机。
- 本机全量副本状态另行区分：第二条已校验完成；第一条复制在约 14:28 中断，未取得 `LOCAL_COPY_VERIFIED`，本次没有重启下载；第三条本次未启动全量下载。三条均可通过 CPFS 时间轴服务查看。

## 授权范围

2026-09-22，用户明确要求将第三条传到现有 CPFS，并从机器人删除已经可靠备份的数据。仅处理当日以下三条记录；不停止 ROS、不控制机器人、不处理新的录制，不恢复原回传 worker。

| 录制 | 完整备份大小 | 本次处理 |
| --- | ---: | --- |
| `realworld_run_20260922_105214_8aa9e716` | 24,526,157,839 字节 | 重新完整验证 CPFS 后释放源大文件 |
| `rec_20260922_110742_1575c94d` | 22,758,917,435 字节 | 此前已校验和回收；本次仅复核，不重复删除 |
| `rec_20260922_114527_79abaee5` | 16,965,931,517 字节 | 独立补传，CPFS 完整验证后再释放源大文件 |

目的地：`/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-22/<run_id>/`。
机器人源父目录：容器 `ex001_turing-localization-1` 内 `/home/robot/flash/recordings_auto/ex001_robot7/2026-09-22/`。

## 第一条已完成（约 14:46）

- 删除前多次独立完整读取 CPFS 的 84 文件并逐文件验证 SHA256，未降低此前文件身份检查。
- 第一条旧导出进程 `186276` 仍占用源录包，因此在核对 PID、启动时间、父进程、完整命令和已验证录包 inode 后，仅通过 pidfd 关闭这个暂停的旧导出进程。原回传 worker `70374` 仍暂停；没有向 ROS 或 recorder 发送停止/恢复指令。
- 父进程暂停使旧导出进程暂留为 zombie；已用固定身份、非线程模式 exited pidfd、空 cmdline/maps、零地址空间及前后身份稳定检查确认它已完全退出。只有该精确历史 PID 的 fd 目录 EACCES 获得例外，其他进程不可读仍拒绝。第一次受此保护拒绝时没有 unlink；修正经过本地测试后，重新完整验证、dry-run、再完整验证才 apply。
- 最终删除 80 个精确清单文件，逻辑大小 **24,526,069,291 字节**。保留 `episode.json`、`events.jsonl`、`return_status.json`、`derive.log` 共 88,548 字节。
- 删除前后即时可用空间增加 **24,506,593,280 字节**；全盘可用量还受其他任务影响，不把所有空间变化归因于本次清理。
- 成功审计：`rescue_followup_20260922/first_after_exit_reclaim.json`，`status=reclaim_complete`、`cpfs_reverified=true`。先前拒绝记录保留，不覆盖。

关于 pidfd 退出判定的依据：[Linux pidfd_open 手册](https://man7.org/linux/man-pages/man2/pidfd_open.2.html)。程序使用 `pidfd_open(pid, 0)`，不使用线程模式；从不为了回收 zombie 恢复旧 worker。

## 第三条传输与清理安排

当前录制服务保留第三条为最后选择，但 `phase=done`；第三条已在 11:57:48 正常结束。新增特例严格要求第三条路径与 run ID 一致、`done`、无 error/运行标志、episode completed/ended_at、LOCAL_READY 和闭合 MCAP。活动、收尾中、错误或身份矛盾状态一律拒绝。

1. 机器人只读计算全文件 SHA256，低优先级、两路并发、16 MiB 分块传到 MinIO。
2. 开发机边接收边校验分块，最后重新完整读盘 SHA256，独占发布 CPFS 最终目录和迁移证据。
3. 等待发布后的元数据稳定，再独立完整读盘验证并检查源清理 dry-run。
4. 再一次完整读盘验证后，检查停止 worker 身份、recorder 状态、源目录/每个 inode、精确文件清单及 FD/mmap 持有情况，再逐个删除已验证源文件。
5. 保留小型 episode/events 元信息，移除 LOCAL_READY 以防旧 worker 重处理；任何异常停止，不自动重试删除。

第三条 MinIO 前缀：`vln-recordings/migration-rescue/20260922_3eff4a5070third/rec_20260922_114527_79abaee5/`。

启动时发现原 `/home/robot/flash/.venv` 缺少 `certifi.core`，首次 uploader 已在导入阶段退出、没有上传源文件。为避免修改 ROS 或原录制环境，新建了独立 `/home/robot/flash/migration_venv_3eff4a5070`，安装与开发机一致的 MinIO 7.2.20；此环境仅供此次迁移，原环境未修补或重启。

当前实际 sender 启动 PID `1821495`，日志 `/dev/shm/flash_migration_3eff4a5070thirdisolated.log`；旧失败 PID `1777909` 已不存在，不应混作运行中的上传。接收 PID `345561`，日志位于开发机 `/opt/vln-data/USERS/flash/vln-pipeline/minio_migration_3eff4a5070third.log`。PID 仅作审计，任何后续操作前都要重新确认身份。

本机完成协调器启动器 PID `15068`，守卫文件 SHA 固定在 `rescue_followup_20260922/third_controller.started.json`；只能轮询等待发布，校验或清理失败即停止。**本机须保持开机联网，协调器依赖本机 SSH。** 第三条本次要求仅为 CPFS 补传，不额外启动本机全量下载。

## 查看状态与判定完成

在已有凭据环境中运行 `check_third_migration_20260922.py` 可只读查看；密码从 `VLN_ROBOT_PASSWORD` 读取，不放入脚本、日志或网页。

关键本机日志相对于本目录：

- `rescue_followup_20260922/third_transfer.launch_result.json`：首轮启动信息。
- `rescue_followup_20260922/third_sender_isolated.started.json`：实际独立环境 uploader。
- `rescue_followup_20260922/third_controller.log`、`third_controller.stderr.log`：完成协调器。
- `rescue_followup_20260922/third_reclaim_dryrun.json`：完整校验后的只检查计划。
- `rescue_followup_20260922/third_reclaim.json`：最终再次完整校验与删除审计。

只有接收日志 `published_verified_raw_copy`、独立复验通过、`third_reclaim.json` 为 `reclaim_complete` 且协调器输出 `third_completed`，才表示“第三条 CPFS 补传和机器人源清理全部完成”。上传进度 100%、MCAP 文件大小或网页可见不能单独作为删除依据。被删除源数据均可从对应 CPFS 完整副本恢复。
