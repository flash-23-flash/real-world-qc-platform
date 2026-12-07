# 真机数据平台与质检平台

两套平台使用不同服务、入口和职责，原始录包保持只读。

## 1. 机器人录制平台

机器人端地址：

```text
http://127.0.0.1:8081/
```

仅负责：话题校验、开始/结束录制、任务结果、磁盘保护和 MinIO 回传状态。录制目录按机器人 ID 隔离：

```text
/mnt/vln-external/vln-recordings/<robot_id>/<date>/<run_id>/
```

## 2. 真机数据回放平台

本机地址：

```text
http://127.0.0.1:8093/
```

该入口由 `timeline_server.py --entry data.html` 提供（开发机端口 8095 → 本机 8093），直接按索引读取 CPFS 的 MCAP，支持多相机 RGB、深度、轨迹、关节与消息字段同步回放，拖动时间轴查看对应时刻。已有 MP4 的旧记录仍支持视频回放，不要求新录制先导出 MP4。

数据平台不加载质检或标注界面，启动时禁止配置 `--annotations-root` 或 `--qc-root`，写入接口关闭。旧 `replay_server.py`（开发机 8093）保留兼容用途，但不再作为本机的数据入口。

启动隧道：

```powershell
powershell -ExecutionPolicy Bypass -File .\open_replay_tunnel.ps1
```

## 3. 真机数据质检平台

本机地址：

```text
http://127.0.0.1:8094/qc.html
```

该入口由独立的 `timeline_server.py` 质检实例提供，负责时间线、ROS 话题抽查、图像/深度/轨迹同步查看、完整性检查、任务分段、提示词/自然语言标注、质量结论、质检报告和版本归档。标注与质检结果写入独立 sidecar，不修改原始录包。

质检隧道：

```powershell
powershell -ExecutionPolicy Bypass -File .\open_qc_tunnel.ps1
```

旧的完整时间线入口仍可通过 `http://127.0.0.1:8092/timeline.html` 访问，但日常质检请使用 8094 的独立入口。两套平台可以同时打开：8093 看数据，8094 做质检；关闭任一隧道不会停止机器人录制或 CPFS 同步。
