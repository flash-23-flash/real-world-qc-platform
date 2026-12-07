# 真机数据质检工作台

质检工作台在现有只读时间轴回放页中增加了自动初筛、任务切段、人工标签、质量结论和数据集版本归档。它只写独立的 QC sidecar，不修改 `raw/bag/*.mcap`、`episode.json` 或回放索引。

## 启动

本地数据已经复制到 `D:\vln-recordings` 时，在 PowerShell 执行：

```powershell
cd C:\Users\admin\Desktop\lzq\artifacts\vln_realworld_pipeline_20260918
..\..\.tmp\vln-replay-tools\Scripts\python.exe .\timeline_server.py `
  --root D:\vln-recordings `
  --cache D:\vln-recordings\.timeline-cache `
  --static .\replay_static `
  --port 8091 `
  --annotations-root D:\vln-recordings-annotations `
  --qc-root D:\vln-recordings.qc-sidecar
```

浏览器打开 `http://127.0.0.1:8091/timeline.html`，选择一条录制后即可看到“质检与任务标注”面板。也可以使用 `start_timeline.py --mode local --root D:\vln-recordings --qc-root D:\vln-recordings.qc-sidecar`。

或直接运行：

```powershell
.\start_qc_workbench.ps1 -Root D:\vln-recordings
```

如果某条录制显示“未建立索引”，先执行：

```powershell
..\..\.tmp\vln-replay-tools\Scripts\python.exe .\timeline_index.py `
  --root D:\vln-recordings `
  --cache D:\vln-recordings\.timeline-cache `
  --session <录制ID>
```

`--qc-root`、`--annotations-root` 必须是录制根目录之外的可写目录；不要把 SQLite 或报告写入 MCAP 目录。

## 质检流程

1. 先点“快速检查”：验证 MCAP 首尾、元数据、话题索引、时间戳样本和图像解码样本。
2. 数据停止回传且索引完整后点“全量检查”：检查所有索引时间戳，并按配置抽查/核对图像分辨率和帧率。
3. 在回放时间轴拖到事件时刻，在任务段中填写：
   - `Nav_Start`、`Nav_Stop`；ObjectNav 还填写 `Manu_Start`、`Manu_Stop`；
   - ObjectNav 类别和“目标在视野中 / 机械臂可达”；
   - Person Following 的性别、上衣、裤装描述；
   - PointNav、Instruction Following 的任务类型和指令。
4. 填写窄道、房间、跨房间、动态/静态障碍物数量、光照、亮度。
5. 选择“正常 / 瑕疵 / 错误（碰撞）”，补充卡顿、路径非最优和证据说明，保存草稿或审核通过。
6. 在自动报告的“需要人工复核”处填写质检员，确认跨模态同步、轨迹语义对齐、碰撞和最短路径结论。
7. 自动检查无失败、报告人工确认、所有片段审核通过且有质量结论后填写版本标签，点击“生成归档版本”。版本写入 `qc-root\versions\<version_id>\manifest.json` 和 `segments.jsonl`，可追溯到源文件指纹。

## 基准配置

质检基准通过 API 保存到 `qc-root\profile.json`，例如：

```json
{
  "name": "ex002-vln-navigation-v1",
  "required_topics": ["/odom", "/tf", "/tf_static", "/livox/lidar", "/livox/imu"],
  "expected_rates_hz": {"/odom": 50, "/livox/imu": 200},
  "expected_resolution": {"/camera/head_stereo_eye/rgb/compressed": [640, 480]},
  "scene_manifest": "scene_list.json",
  "calibration_manifest": "calibration.json"
}
```

保存接口：`POST /api/timeline/qc/profile`；查询接口：`GET /api/timeline/qc/profile`。报告中缺少基准的项目会显示“待核验”，不会自动判定为通过。

## 只读与安全边界

- 服务仅绑定 `127.0.0.1`；远程访问应使用 SSH 隧道。
- 自动扫描只读打开 MCAP 和索引；不会执行 ROS 命令、启动/停止录制或删除文件。
- 原始录制、回放缓存、人工标注和 QC 版本分目录保存。
- 快速检查是初筛；自动扫描不能替代碰撞、最短路径、视觉语义和机械臂可达性的人工复核。
> Platform split: the data replay UI and the QC workbench are separate entries.
> Open `http://127.0.0.1:8093/` for read-only replay; open
> `http://127.0.0.1:8094/qc.html` for scanning, segmentation, review and
> dataset-version publishing. Both services read the same verified recordings,
> while QC writes only to the external `qc-root` sidecar.
