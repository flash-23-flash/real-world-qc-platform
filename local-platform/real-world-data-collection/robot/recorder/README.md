# 真机网页录制器

新机器请从仓库根目录按 [完整部署说明](../../../README.md) 使用 `scripts/deploy_robot_recorder.sh`。本目录是录制器源码；部署工具会把它与回传 worker 的依赖组装成独立运行目录，不能只复制 `web_recorder.py`。

## 操作流程

1. 打开部署成功后给出的网页地址，填写操作人姓名。
2. 选择导航、操作或 DAgger。导航与拿零食支持自动生成任务、点击“换一条”；跨房间任务需在现场明确起终点。
3. DAgger 必须选择：即将碰撞、偏航、轨迹不合理（类似 S 型）、脱困（已发生碰撞）。未选原因时前端禁用开始按钮，后端也拒绝请求；每条录制重新选择。
4. 确认话题选择并完成校验，然后手动开始。服务启动本身不会录制，也不会向机器人发送运动命令。
5. 结束时填写成功、失败、部分完成或无法判断；非成功必须填写说明。等录包正常收尾再离开页面。定时或磁盘保护结束的包仍需补充结果。

## DAgger 数据约定

`episode.json` 保存 `task_type=DAgger`、`task_category=dagger`、`operator_name`、`dagger_reason`、`dagger_reason_label` 和完整 `collection_task`。原因编码分别为 `imminent_collision`、`heading_deviation`、`unreasonable_trajectory`、`collision_recovery`，中文标签由服务端生成，不能由请求伪造。`events.jsonl` 的开始事件也保存这些字段。

默认 DAgger 仅保存在本地，不自动上传、不自动删除，网页显示 `local_only`。该保留量不计入自动回传积压，但仍占真实磁盘空间，低空间保护仍生效。普通数据沿已配置回传管线处理；回传和清理规则见根目录部署说明。

若设置 `VLN_CONTROL_AUDIT_DIR`，录制结束时会只读采集控制程序日志中明确的接管事件，并关联录制时间窗。没有日志时记录 `unavailable`，不能根据速度或 DAgger 类别推断接管时间。日志读取有文件数、字节数及事件数上限。

## 输出和话题

```text
<output>/<robot_id>/<YYYY-MM-DD>/<run_id>/
  episode.json
  events.jsonl
  recording_command.json
  recorder.log
  raw/bag/metadata.yaml
  raw/bag/*.mcap
  LOCAL_READY
  return_status.json
```

`LOCAL_READY` 仅在 rosbag2 正常退出、非空消息及存储格式/文件完整性检查通过后写入。MCAP 大文件最多等待 300 秒安全收尾；强制终止、缺失 metadata 或损坏包不进入回传。放弃和中断的原包保留本地。

默认 `rec.conf`（EX001）和 `rec_ex002.conf`（EX002）保留机型对应的完整相机配置，按实际 ROS 话题发现和页面所选分组录制；不会为了减少体积自动移除手部相机。可选的 `rec_ex001_10hz.conf` 来自 `users/leonli/simplify_record`，仅头部/底盘 RGB 与 depth，必须显式选用。该配置通过 `camera_downsample.json` 启动抽帧和深度压缩节点；默认 EX001/EX002 配置不会启动这些派生相机节点。操作任务需手部相机时不要选这个精简配置。

## 测试

在仓库根目录执行：

```bash
python3 -m unittest discover -s robot/recorder/tests -p 'test_*.py' -v
```

需要 PyYAML；离线测试不需要 ROS 或机器人，覆盖录制生命周期、两种存储格式、必选原因的 HTTP 和后端校验、元数据持久化、任务生成、保留数据与磁盘保护、EX001/EX002 默认配置及可选抽帧配置。真实机器仍需部署预检并录一条短包，验证当前驱动话题和 MCAP 插件。
