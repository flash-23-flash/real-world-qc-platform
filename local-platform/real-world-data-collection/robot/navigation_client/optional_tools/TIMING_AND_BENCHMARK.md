# 真机链路计时与 Benchmark 设计（可选工具）

## 1. 计时口径

| 环节 | 字段 | 起止点 | 备注 |
|---|---|---|---|
| 参考轨迹规划 | `planned_path.timing.api_total_s` | Web API 收到请求至 Nav2 路径采样完成 | 包含启动 ROS helper；`nav2_compute_s` 是纯 Nav2 请求 |
| 图像预处理 | `timing.last.preprocess_s` | 相机内参重采样开始至完成 | 四路图像合计 |
| 图像编码 | `timing.last.encode_s` | JPEG/PNG/Base64/JSON 构造 | RGB 已是 JPEG，Depth 已是 PNG |
| 上传发送 | `upload_send_s` | HTTP 请求开始至最后一个请求字节交给 socket | `upload_estimate_s` 需机器人和服务端时钟同步 |
| 服务端解码 | `server_decode_s` | Base64/JPEG/PNG 解码开始至 numpy 数据就绪 | 不包含 FastAPI 接收 JSON body 的时间 |
| 模型推理 | `model_inference_s` | System2 + 可选 System1/反投影 | 可继续看 `visual_tower_s`、`llm_s` 和 `system1_or_backproject_s` |
| HTTP 往返 | `http_roundtrip_s` | 请求开始至响应 body 下载完成 | `communication_overhead_s = HTTP往返 - server_total` |
| 响应下发 | `download_s` | 收到响应头至响应 body 下载完成 | `download_estimate_s` 需两端时钟同步 |
| 轨迹发布 | `trajectory_dispatch_s` | JSON 构造至 ROS publish 返回 | 只是发布，不代表底盘执行完 |
| 轨迹执行 | `trajectory_execution_s` | 发布 chunk 至定位达到末端位置和朝向 | 被下一 chunk 覆盖会标记 `interrupted_by_next_chunk`，不计入成功平均 |
| 网页图像滞后 | 浏览器表格“图像到网页显示” | ROS 图像时间戳至 `<img>.onload` | 浏览器通过 `/api/state.served_at` 估计与机器人时钟偏差 |

网页展示最近一次和最近 100 次平均；完整单步记录写入客户端 JSONL 日志。

### 2026-08-13 已有基线

| 数据 | 样本 | 平均 | P50 | P95 | 说明 |
|---|---:|---:|---:|---:|---|
| 真机任务 A 模型推理 | 26 步 | 1.141 s | 1.104 s | 1.538 s | 视觉塔均值 0.431 s，LLM 均值 0.507 s |
| 真机任务 B 模型推理 | 100 步 | 1.423 s | 1.411 s | 1.832 s | 视觉塔均值 0.497 s，LLM 均值 0.547 s |
| `xuehua_7F` Nav2 纯规划 | 1 次 | 0.291 s | — | — | 原始 10 点，固定采样 5 点 |
| 规划 API 总耗时 | 1 次 | 2.089 s | — | — | 其中约 1.798 s 是启动 ROS helper/发现开销 |

旧日志未记录请求上传、响应下发和轨迹 chunk 完成回执，因此这三项从下一次新任务开始统计，不能从历史日志准确反推。规划优化优先改为长驻 ROS ActionClient，避免每次启动 helper；WebSocket 对 Nav2 搜索本身没有帮助。

## 2. HTTP 与 WebSocket + 二进制对比

| 项目 | 当前 HTTP JSON | 建议优化 | 预期影响 |
|---|---|---|---|
| 连接 | `requests.Session` Keep-Alive | 单条持久 WebSocket | 已经没有每步 TCP 重连，握手收益较小 |
| RGB | JPEG 后 Base64 | JPEG 二进制帧 | 去掉 Base64 约 33% 体积膨胀和一次编解码 |
| Depth | PNG 后 Base64 | PNG/压缩 uint16 二进制帧 | 同样去掉 Base64；可进一步评估 zstd，但不要有损压缩深度 |
| Pose/控制 | JSON | 小 JSON 或 MessagePack | 数据很小，收益有限 |
| 服务响应 | JSON | JSON/MessagePack | 响应很小，收益有限 |
| 网页画面 | 200 ms HTTP 轮询 JPEG | WebSocket/MJPEG/WebRTC 推送 | 可去掉 0–200 ms 轮询等待；高帧率优先 WebRTC |
| 模型推理 | 不变 | batching、量化、KV/视觉缓存 | WebSocket 无法降低这部分，通常仍是主要耗时 |

是否值得迁移应以页面的新计时表为准：若 `model_inference_s` 占端到端 80% 以上，先优化模型；若 `communication_overhead_s` 和 `request_bytes` 明显偏大，再迁移二进制 WebSocket。

## 3. 真机 Benchmark 的嵌入位置

Benchmark 应作为 Dashboard 的任务编排层，不能嵌入模型服务，也不应侵入精简的 `robot_client.py`：

```text
栅格地图 + tracked_pose
  -> Benchmark 候选目标生成/筛选
  -> Nav2 只规划得到参考路径
  -> 操作员预览确认
  -> robot_client 调模型并执行
  -> JSONL 汇总成功率、SPL、碰撞、步数和分段耗时
```

距离分桶必须用 Nav2 路径弧长，不用起终点欧氏距离：`0–5 m`、`5–10 m`、`10–20 m`。候选目标从地图自由栅格采样，并且必须通过 `ComputePathToPose` 验证可达。

形状标签根据规划路径自动计算，同时允许人工复核：

- `straight`：累计转角小，路径长度接近起终点直线距离。
- `L`：存在一个主要的约 90° 转弯。
- `U`：累计转角接近或超过 180°，且路径长度明显大于直线距离。
- `narrow`：路径上较大比例点到占据栅格/膨胀障碍的净空低于阈值；必须使用代价地图净空复核。

每条任务保存 `map_name/start_pose/goal_pose/path_length/distance_bucket/shape/reference_path/random_seed`。默认只生成和预览，不自动启动机器人；批量执行仍需显式确认。

推荐第一阶段先在每张地图人工标注 5–10 条 L/U/狭窄通道任务作为稳定回归集；第二阶段再增加随机自由点生成，避免自动形状分类误标导致指标失真。
