# InternVLA-N1 真机部署与客户端接口

本文面向机器人侧客户端开发，协议以当前代码 `deploy/vln_server.py`、
`deploy/navigation_agent.py` 和 `deploy/run_vln_service.py` 为准。

> 当前建议：模型先部署在 GPU 开发机/云端，机器人只运行 ROS2 客户端、A*、轨迹执行和调试界面。
> 这样模型权重或推理代码更新时不需要重新制作机器人镜像。

## 1. 系统边界

```text
调试界面
  选择/输入目标
       |
机器人客户端（ROS2）
  定位 + 全局 A* -> 参考路径采样 -> init_session
  两路 RGB/Depth + 当前位姿     -> navigate
  command_type 分派 -> MPC / 局部规划 / 离散动作执行
       |
       | HTTP JSON（建议仅在可信内网或 SSH/VPN 隧道内使用）
       v
GPU 模型服务
  System2: 图像和导航目标 -> pixel goal / 离散动作
  System1: pixel goal + 底盘 RGB-D -> 连续局部轨迹（双系统模式）
```

模型服务不直接发布 `/cmd_vel`，急停、避障、速度限制和控制闭环必须留在机器人侧。

## 2. 上线前必须确认

| 项目 | 当前可用参考 | 上线前结论 |
|---|---|---|
| 真机 | 仓库已有 `ex001`、`go2` profile；EX001 资料更完整 | **待确定具体机器人编号和现场 IP** |
| ROS | 现有客户端使用 ROS2 `rclpy` | **待确认机器人镜像的 ROS2 发行版** |
| 容器 | 旧记录为 `ex001_turind_3d-localization-1` | **待在目标真机确认容器名、依赖和设备权限** |
| 两路相机 topic | 旧 EX001 只记录一组底盘 RGB-D | **待提供头部及底盘 RGB/Depth 的 4 个 topic** |
| 定位坐标 | 接口使用世界坐标位置和 `xyzw` 四元数 | **待确认 map/odom/base_link TF 和高度轴** |
| 相机标定 | 服务目前写死训练/仿真标定，见 3.4 | **真机必须核准内外参、分辨率及 depth 对齐关系** |
| 执行器 | 已有 MPC/PID 示例，可发布 `Twist` | **需真机低速验收，不能直接视为生产控制器** |
| 服务地址 | 默认建议 `http://<GPU_IP>:44911` | **待分配 IP、端口和连通方式** |

## 3. 模型服务部署

### 3.1 默认权重

```text
/opt/vln-data/open_data/InternData-N1/checkpoints/InternVLA-N1-System2-lora-r32-pct30-Qwen3VL_SelfCollected_PointNav_UnifiedPixel-pct30-Qwen3VL_PointNav_Sys1_UnifiedPixel
```

该目录是可直接加载的合并双系统 checkpoint，并且包含 processor/tokenizer 文件。

### 3.2 默认启动：双系统、输出连续轨迹

```bash
cd /opt/vln-data/USERS/evanli/code/action2pixelGoal
bash deploy/start_vln_service.sh
```

脚本的默认配置已经固定为：

- Python：`/opt/vln-data/USERS/evanli/conda/envs/internnav-qwen3vl/bin/python`
- 模式：`dual_system`
- 权重及 processor：3.1 中的合并 checkpoint
- 地址：`0.0.0.0:44911`

脚本通过 `nohup` 在后台启动。日志和 PID 文件写入 `inference_logs/`，文件名为：

```text
inference_logs/<端口>_<UTC时间戳>.log
inference_logs/<端口>_<UTC时间戳>.pid
```

例如：`inference_logs/44911_20260810_143015.log`。启动后可用脚本打印的路径查看日志：

```bash
tail -f inference_logs/44911_20260810_143015.log
```

指定物理 GPU、端口或日志目录：

```bash
GPU_ID=2 PORT=44912 LOG_DIR=/tmp/internnav_logs \
  bash deploy/start_vln_service.sh
```

`GPU_ID` 默认是 `0`，也可设为 `1` 或 `2`。脚本会把它写入
`CUDA_VISIBLE_DEVICES`；因此服务代码日志里显示的仍是 `cuda:0`，实际对应 `GPU_ID`
指定的物理显卡。例如 `GPU_ID=2` 表示使用机器上的第 3 张卡。

同一张卡当前只启动一个模型服务实例。若三张卡各启动一个实例，需要使用不同端口：

```bash
GPU_ID=0 PORT=44911 bash deploy/start_vln_service.sh
GPU_ID=1 PORT=44912 bash deploy/start_vln_service.sh
GPU_ID=2 PORT=44913 bash deploy/start_vln_service.sh
```

健康检查：

```bash
curl http://127.0.0.1:44911/api/health
```

预期 `nav_service_ready` 为 `true`。机器人侧 URL 配置为
`http://<GPU开发机可达IP>:44911`。当前接口没有鉴权和 TLS，不应直接暴露到公网。

停止服务时读取对应 PID 文件并先发送 `TERM`，不要使用模糊进程名批量杀进程：

```bash
kill -TERM "$(cat inference_logs/44911_20260810_143015.pid)"
```

### 3.3 两种运行模式

| 参数 | 模型加载 | 普通 pixel goal 的结果 | 客户端职责 |
|---|---|---|---|
| `--mode dual_system` | `InternVLAN1ForCausalLM` 合并权重 | System1/NavDP 生成局部连续轨迹 | 跟踪 `trajectory`；边缘哨兵仍可能产生离散动作 |
| `--mode system2` | Qwen3-VL 基座，可叠加 `--lora_path` | 当前 `--pixel_goal_mode` 下优先返回 `plan_goal`；反投影失败时返回 fallback 轨迹 | 本地规划到 `plan_goal`，或处理离散动作/fallback 轨迹 |

纯 System2 示例（`BASE_MODEL` 和 `SYSTEM2_LORA` 需替换成实际路径）：

```bash
python deploy/run_vln_service.py start \
  --mode system2 \
  --model_path "${BASE_MODEL}" \
  --processor_path "${BASE_MODEL}" \
  --lora_path "${SYSTEM2_LORA}" \
  --pixel_goal_mode \
  --pixel_goal_camera chassis \
  --host 0.0.0.0 \
  --port 44911
```

不要为正式闭环增加 `--sys2_eval_only`：该参数只解析 System2 输出，普通像素会返回占位轨迹，适合模型评测而非真机执行。

主要启动参数：

| 参数 | 默认值 | 说明 |
|---|---:|---|
| `--mode` | `dual_system`（Python 入口） | `dual_system` 或 `system2` |
| `--model_path` | 必填 | 合并模型或 System2 基座路径 |
| `--processor_path` | 自动推导 | 建议显式传入，避免权重/processor 不匹配 |
| `--lora_path` | 空 | 仅 `system2` 生效 |
| `--pixel_goal_camera` | `chassis` | pixel goal 所属相机，决定使用哪路 depth 反投影 |
| `--pixel_goal_mode` | 关闭 | 当前统一 pixel 模型应开启；启动 shell 已固定开启 |
| `--disable_depth_local_planner` | 关闭 | 关闭 System2 fallback 的 depth 局部 A* |
| `--sys2_eval_only` | 关闭 | 仅评测 System2，不用于正式闭环 |
| `--host` / `--port` | `0.0.0.0` / `8000` | shell 默认端口为 `44911` |

### 3.4 服务当前使用的相机参数

服务内部将输入 resize 到 `384 x 384`，但 pixel 坐标和反投影仍按原始 `640 x 480` 语义处理。

| 相机 | 位置 `[x,y,z]` m | 分辨率 | Depth HFOV | Depth 范围 |
|---|---|---:|---:|---:|
| head | `[0.1106, 0.0001, 1.4743]` | 640×480 | 67.12° | 0–5 m |
| chassis | `[0.2956, -0.0135, 0.1662]` | 640×480 | 107.34° | 0–5 m |

这些值目前写死在 `deploy/run_vln_service.py`，接真机前应改为目标机器人的标定配置；仅缩放图像而不同步内参会导致 pixel goal 反投影偏移。

## 4. HTTP 接口

### 4.1 通用约定

- Content-Type：`application/json`。
- 距离单位：米；角度内部为弧度。
- 世界位姿：`position=[x,y,z]`，`rotation=[qx,qy,qz,qw]`。
- 局部平面坐标：`[forward,left]`，即前方为正、左方为正。
- Base64 字段只传图像文件字节的标准 Base64 文本，不带 `data:image/...;base64,` 前缀。
- 同一次请求中的图像和 pose 应来自同一时间附近；建议时间差不超过 100 ms。

### 4.2 初始化会话

`POST /api/init_session`

请求字段：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---:|---|
| `reference_path` | `float[][]` | 是 | 世界坐标 A* 参考路径，每点 `[x,y,z]`，至少 1 点，最后一点必须是最终目标；z 规则见下文 |
| `task_type` | `string` | 建议 | `pointnav` 或 `objectnav` |
| `goal_category` | `string/null` | ObjectNav 是 | ObjectNav 类别；PointNav 不传 |
| `task_instruction` | `string/null` | 否 | 兼容字段；显式 `task_type` 优先 |
| `reference_path_source` | `string/null` | 否 | 建议填 `client_astar`、`goal_only` 等，仅记录来源 |
| `session_id` | `string/null` | 否 | 不传则服务生成 UUID；同名会覆盖旧会话，客户端应避免复用 |

PointNav 示例：

```json
{
  "reference_path": [[1.2, 0.3, 0.0], [4.1, 0.5, 0.0]],
  "task_type": "pointnav",
  "goal_category": null,
  "task_instruction": "PointNav",
  "reference_path_source": "client_astar",
  "session_id": "robot-ex001-20260810-001"
}
```

成功响应：

```json
{
  "session_id": "robot-ex001-20260810-001",
  "status": "ready",
  "reference_path": [[1.2, 0.3, 0.0], [4.1, 0.5, 0.0]],
  "num_waypoints": 2,
  "task_type": "pointnav",
  "goal_category": null
}
```

#### A* 参考路径采样

客户端需同时支持以下策略，并通过配置选择：

1. `spacing`：沿 A* 折线按弧长每 3 m 采一个点。
2. `fixed_count`：沿整条折线按等弧长采固定数量的点，**这是默认模式，默认 5 个点**。

默认客户端配置应为：

```yaml
reference_path_sampling_mode: fixed_count
reference_path_fixed_count: 5
reference_path_spacing_m: 3.0  # 仅切换到 spacing 模式后生效
```

NavArena 参考客户端中的对应参数为：

```text
--reference-path-spacing 0      # <= 0 表示固定点数模式，默认值
--max-reference-points 5        # 默认 5，作为点数上限
```

若显式传入 `--reference-path-spacing 3`，才会覆盖固定点数逻辑，切换成每 3 m 采样。

共同规则：

- 不发送机器人当前起点，避免它马上被判定 visited；发送前方采样点。
- 最终目标必须精确作为最后一点，不能因取整丢失。
- 路径总长小于 3 m 时，允许且应发送仅一个点：`[goal]`。
- 去掉连续重复点；最终结果仍须至少一个点。
- 采样应按折线累计弧长，而不是按 A* 数组下标。
- 当前服务会把距离机器人小于 0.8 m 的参考点自动标记为已访问；接近最终目标阈值会直接返回 STOP。

#### `z=0` 是否有影响

有可能有影响。当前代码存在两套距离计算：最终停止条件只使用世界坐标的 `x/y`，但中间参考点的 visited 判定使用完整三维距离。如果机器人 pose 的 z 明显不为 0，而参考路径全部填 0，中间点可能因为竖直方向差值而一直无法进入 0.8 m visited 阈值。

约定如下：

- 若定位系统的 `base_link` pose 在导航平面上始终输出 `z=0`，参考路径使用 `z=0` 没有影响。
- 若 pose 的 z 非零，参考路径每个点应使用同一导航平面的真实 z，至少保证与机器人 pose 的 z 一致。
- 更稳妥的后续服务端优化是把中间点 visited 判定也改成纯 `x/y` 平面距离；完成该修改前，客户端不能无条件写死 z=0。

### 4.3 单步导航

`POST /api/navigate`

| 字段 | 类型 | 必填 | 编码/语义 |
|---|---|---:|---|
| `session_id` | `string` | 是 | 初始化返回的 ID |
| `current_pose.position` | `float[3]` | 是 | 与参考路径相同的世界坐标系，米 |
| `current_pose.rotation` | `float[4]` | 是 | `xyzw` 单位四元数；发送前必须归一化，零范数或非有限值不得发送 |
| `rgb_base64` | `string` | 是 | head RGB；JPEG 或 PNG，解码后 RGB uint8 |
| `depth_base64` | `string/null` | 模式相关 | head depth；单通道 16-bit PNG，uint16 毫米 |
| `bev_rgb_base64` | `string/null` | 双系统是 | chassis RGB；JPEG 或 PNG |
| `bev_depth_base64` | `string/null` | 双系统是 | chassis depth；单通道 16-bit PNG，uint16 毫米 |
| `map_base64` | `string/null` | 否 | 保留字段，当前未使用 |

推荐图像约定：

- RGB 网络传输优先 JPEG（质量 85–95），需要无损复现时用 PNG。
- Depth 必须使用 **uint16 毫米 PNG**：`1 m -> 1000`，`0` 表示无效值；不要发 uint8 深度图。
- RGB 与同相机 depth 必须配准或提供与服务配置一致的内外参。
- 默认 `pixel_goal_camera=chassis`，因此 chassis RGB-D 对闭环最关键；head RGB 是 VLM 主视角。

当前服务端直接用四元数构造旋转矩阵，没有替客户端归一化。非单位四元数会产生错误的旋转矩阵和局部目标，因此接口层面应视为**必须归一化**。客户端建议同时校验 `abs(norm(q)-1) <= 1e-3`；超过阈值则归一化，范数接近 0 时停车并上报定位错误。

请求结构示例（Base64 内容省略）：

```json
{
  "session_id": "robot-ex001-20260810-001",
  "current_pose": {
    "position": [1.05, 0.28, 0.0],
    "rotation": [0.0, 0.0, 0.0872, 0.9962]
  },
  "rgb_base64": "...",
  "depth_base64": "...",
  "bev_rgb_base64": "...",
  "bev_depth_base64": "...",
  "map_base64": null
}
```

响应字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `session_id` | `string` | 会话 ID |
| `step_id` | `int` | 当前会话推理步编号 |
| `trajectory` | `float[][]` | 累计局部轨迹点 `[forward,left]`，单位米；某些命令类型下只是 `[[0,0]]` 占位 |
| `visited_flags` | `int[]` | 与初始化参考路径等长，`1` 为已访问 |
| `metadata` | `object` | 执行模式、动作、pixel goal、调试信息等 |
| `success` | `bool` | 正常响应为 `true`；异常通常直接返回 HTTP 4xx/5xx |

### 4.4 客户端必须按 `command_type` 分派

不要只判断 `trajectory` 是否存在。服务为了固定响应 schema，在离散动作和 `plan_goal` 模式下也会返回 `[[0,0]]` 占位。

| `metadata.command_type` | 有效输出 | 处理方式 |
|---|---|---|
| `trajectory` | 顶层 `trajectory` | 连续局部轨迹跟踪；点是相对当前 base 的累计位置，不是速度，也不是逐点 delta |
| `plan_goal` | `metadata.plan_goal=[forward,left]` | 机器人侧局部 A*/TEB 等规划到该局部目标；忽略占位 trajectory |
| `action_sequence` | `metadata.actions=int[]` | 按离散动作执行；忽略占位 trajectory |

兼容顺序建议：

```text
若 llm_output == STOP 或 actions 含 0 -> 立即停止
否则若 command_type == plan_goal      -> 局部规划
否则若 command_type == action_sequence-> 离散执行
否则                                  -> 连续轨迹跟踪
```

离散动作编码（与当前 `navigation_agent.py` 和 NavArena proxy 一致）：

| code | 动作 | 建议真机原语 |
|---:|---|---|
| 0 | STOP | 立即发布零速度并结束/暂停本任务 |
| 1 | FORWARD | 前进 0.25 m（距离需做机器人配置） |
| 2 | LEFT | 原地左转 15° |
| 3 | RIGHT | 原地右转 15° |
| 5 | 历史兼容码，语义未统一 | 旧真机客户端表示 LOOK_DOWN，NavArena proxy 按 FORWARD；正式协议确认前应停车报错 |

统一 pixel 模型还有边缘哨兵：`u<=0 -> LEFT`、`u>=639 -> RIGHT`、
`v>=479 -> STOP`。服务端已将哨兵转换成 `actions`，客户端不要再次根据 pixel 坐标重复判定。

典型连续轨迹响应：

```json
{
  "session_id": "robot-ex001-20260810-001",
  "step_id": 1,
  "trajectory": [[0.0, 0.0], [0.18, 0.01], [0.37, 0.03]],
  "visited_flags": [0, 0],
  "metadata": {
    "mode": "pixel_goal",
    "command_type": "trajectory",
    "pixel_goal": [321, 417],
    "pix_goal_camera": "chassis",
    "llm_output": "(321,417)"
  },
  "success": true
}
```

### 4.5 会话管理

| 接口 | 方法 | 用途 |
|---|---|---|
| `/api/health` | GET | 服务和模型是否就绪 |
| `/api/sessions` | GET | 查看活跃会话 |
| `/api/reset_session?session_id=<id>` | POST | 清空指定会话的历史、visited 和步号 |

当前没有删除会话接口和自动过期机制。长时间运行、多次创建新 ID 会累积显存外的会话状态，正式部署前建议增加 session 删除/TTL。

## 5. 机器人客户端设计

### 5.1 推荐节点划分

```text
goal/debug UI
   -> global planner (A*) -> reference sampler
   -> InternNav HTTP client
        <- head/chassis RGB-D + TF/odom
        -> command dispatcher
             trajectory -> MPC/轨迹跟踪器
             plan_goal  -> 本地规划器 -> 跟踪器
             actions    -> 离散原语控制器
        -> safety supervisor -> /cmd_vel
```

HTTP 推理与控制线程必须解耦：模型请求期间继续运行现有轨迹控制，但设置轨迹超时；超时、断网、图像过旧或新命令无效时发布零速度。

### 5.2 任务结束状态机

客户端是最终任务状态的裁决方，每个 session 默认最多执行 **100 个模型步**：

```text
每个控制周期先计算机器人与最终目标的世界坐标 XY 距离
  距离 <= 0.5 m
    -> 强制发布零速度
    -> 取消剩余轨迹/离散动作
    -> task_status = SUCCESS
  已执行模型步数 >= 100 且仍未成功
    -> 强制发布零速度
    -> task_status = FAILED
    -> failure_reason = MAX_STEPS_TIMEOUT
  HTTP/传感器/控制 watchdog 超时
    -> 强制发布零速度
    -> task_status = FAILED
    -> failure_reason = TIMEOUT
  否则
    -> 请求下一模型步并执行
```

这里的“步”指一次成功的 `/api/navigate` 请求响应，不是 MPC 的 10 Hz 控制周期。建议额外设置单次 HTTP timeout 和整任务 wall-clock timeout，具体秒数在真机延迟测试后确定。服务端自身已有 0.5 m STOP，但客户端仍必须独立实现，不能把安全停止依赖网络响应。

### 5.3 轨迹转换与 MPC

- 模型轨迹是当前机器人 base 坐标系下的累计点 `[forward,left]`。
- 每次收到响应，用请求时对应的 pose 将轨迹整体变换到 odom/map，再交给跟踪器。
- NavArena 的参考实现位于 `navarena/scripts/internnav_navarena_proxy.py::_trajectory_to_waypoints`：累计点先差分，再显式拆成“原地转向 + 前进”。这是仿真 waypoint 执行语义；真机 MPC 可直接跟踪变换后的连续曲线，不必机械复制拆分逻辑。
- 仓库已有 `scripts/realworld/controllers.py::Mpc_controller`，预测步长 `N=20`、控制周期 0.1 s。旧客户端会跳过轨迹前 3 点，并跟踪剩余全部点，不是“只执行前 9 点”。
- 真机首版建议每次只采用前 9 个**有效前视点**，新响应到达后滚动替换；少于 9 个则用终点补齐或由控制器自然处理。
- 只有 1 个轨迹点时，现有 `interp1d` 型 MPC 会失败。客户端必须单独处理：若点接近 `[0,0]` 则停车；否则用 PID/局部目标控制，或复制终点构造至少 2 点后再进入 MPC。
- 对轨迹设置最大长度、曲率、速度和时间戳检查；不能把异常坐标直接交给底盘。

### 5.4 离散动作序列执行

收到 `metadata.command_type == "action_sequence"` 后，必须停止当前 MPC 轨迹并进入离散动作控制器，不能把顶层 `[[0,0]]` 占位轨迹交给 MPC。

执行规则：

1. 按 `metadata.actions` 数组顺序逐个执行，最多处理本响应允许的动作数。
2. 每个动作以 odom/TF 闭环到达目标距离或目标角度，不建议只按固定时间开环发布速度。
3. 动作执行期间仍持续检查最终目标 0.5 m、急停、避障和 watchdog。
4. 一个动作完成后再执行下一个；新模型命令到达时，通过单线程 command dispatcher 原子替换，避免 MPC 和离散控制同时发布 `/cmd_vel`。
5. `STOP(0)` 优先级最高：清空动作队列和轨迹，立即零速度，并根据停止原因决定成功或失败。到达最终目标 0.5 m 或服务 `stop_reason=close_to_final_goal` 时记成功；模型提前 STOP 但未到目标时建议记 `FAILED/PREMATURE_STOP`，由现场策略决定是否允许重试。
6. `FORWARD(1)`：以收到命令时的 base pose 为起点，生成前方 0.25 m 局部目标，由 PID/短程控制器闭环执行。
7. `LEFT(2)` / `RIGHT(3)`：以当前 yaw 为基准分别生成 `+15°/-15°` 目标，原地闭环旋转。
8. `5` 是历史兼容码，旧真机代码把它用于 LOOK_DOWN，NavArena proxy 又按 FORWARD 处理，语义并不统一。正式客户端必须依据最终采用模型固定含义；未确认前收到 5 应停车并上报 `UNSUPPORTED_ACTION`，不能默认前进。
9. 未知动作码、空动作且无有效轨迹、NaN/越界值均视为不可执行响应，停车并记录错误。

动作完成阈值、最大速度及单动作 timeout 应进入机器人 profile，例如：

```yaml
discrete_forward_m: 0.25
discrete_turn_deg: 15.0
forward_tolerance_m: 0.03
turn_tolerance_deg: 2.0
action_timeout_s: 5.0
```

### 5.5 可复用的旧真机代码及限制

| 文件 | 可复用内容 | 当前限制 |
|---|---|---|
| `scripts/realworld/client_profiles.py` | EX001/Go2 的部分 topic 和内参 | 每个 profile 只有一组 RGB-D，没有双相机配置 |
| `scripts/realworld/controllers.py` | MPC、PID 原型 | 单点轨迹不支持，参数未经本次真机标定 |
| `scripts/realworld/http_internvla_client.py` | ROS2 同步、odom、Twist 控制、多线程框架 | 调用旧 `/eval_dual` multipart API，不兼容本文接口；depth 还使用旧的 1/10000 m 编码 |
| `scripts/realworld/README_DEPLOY.md` | EX001 容器和 SSH 隧道流程 | 服务/API/单相机内容已过时，不能直接照搬协议 |

因此应基于它们新建 v2 客户端，而不是只修改旧客户端 URL。

### 5.6 ROS2 topic 建议

2026-08-11 已在真机 `xr@PRIVATE_NETWORK_HOST` 的
`ex001_turing-navigation-1` 容器中实测确认：

| 功能 | topic | 类型 | 现场状态 |
|---|---|---|---|
| head RGB | `/camera_head_front/color/image_raw` | `sensor_msgs/msg/Image` | 已收到 |
| head Depth | `/camera_head_front/depth/image_raw` | `sensor_msgs/msg/Image` | 已收到 |
| chassis RGB | `/camera_chassis_front/color/image_raw` | `sensor_msgs/msg/Image` | 已收到 |
| chassis Depth | `/camera_chassis_front/depth/image_raw` | `sensor_msgs/msg/Image` | 已收到 |
| Odom | `/odom` | `nav_msgs/msg/Odometry` | 已收到，当前 z=0 |
| 地图定位 pose | `/tracked_pose` | `geometry_msgs/msg/PoseStamped` | topic 存在，但检查时 publisher=0，定位未启动 |
| 推理轨迹 | `/trajectory_chunk` | `std_msgs/msg/String` | `alg_interface_node` 已订阅 |
| 起点相对轨迹 | `/trajectory_chunk/odom_from_start_position` | `std_msgs/msg/String` | topic 存在 |
| 安全遥操速度 | `/local_nav/safety_ctrl_cmd_vel` | `geometry_msgs/msg/Twist` | `alg_interface_node` 已订阅，启用安全遥操后使用 |
| 原始底盘速度 | `/chassis/cmd_vel` | `geometry_msgs/msg/Twist` | 有 5 个 publisher，不建议客户端直接竞争发布 |
| 导航状态 | `/local_nav/system_status` | `protocol/msg/LocalNavStatus` | 已收到；检查时 `31000/no task` |
| 导航错误 | `/local_nav/system_error` | `common_msgs/msg/ErrorCode` | topic 存在 |
| 安全反馈 | `/local_nav/safety_nav_state` | `protocol/msg/SafetyNavState` | topic 存在 |

机器人客户端 v2 当前配置：

```yaml
head_rgb_topic: /camera_head_front/color/image_raw
head_depth_topic: /camera_head_front/depth/image_raw
chassis_rgb_topic: /camera_chassis_front/color/image_raw
chassis_depth_topic: /camera_chassis_front/depth/image_raw
odom_topic: /odom
trajectory_topic: /trajectory_chunk
navigation_status_topic: /local_nav/system_status
navigation_error_topic: /local_nav/system_error
```

客户端应记录实际 `sensor_msgs/Image.encoding`。建议 head/chassis 分别做 RGB-D 近似同步，然后以 pose 插值到选定图像时间戳；不要用 HTTP 发包时刻的最新 pose 替代采集时刻 pose。

现场 observe 测试中，简单读取每个 topic 的“最新帧”会出现约 0.18–0.28 s 的最大时间差，超过当前 0.15 s 安全阈值。v2 客户端现已为四路图像保存短队列并选择时间差最小的组合，2026-08-11 实测送模帧组 skew 为 `0.024 s`。当前 pose 使用队列中最近的 odom；执行阶段还应增加 odom 时间插值，不能只放宽阈值。

### 5.7 CX001/EX001 已有执行接口

以下接口来自 `deploy/cx001_interface.md`，并已在目标真机确认接口实际存在。

| 用途 | 接口 | 类型 |
|---|---|---|
| 切换推理轨迹到 odom 坐标 | `/local_nav/trajchunk_by_odom` | `protocol/srv/ServiceSetBool` |
| 下发推理轨迹 | `/trajectory_chunk` | `std_msgs/msg/String` |
| 下发相对任务起点的回放轨迹 | `/trajectory_chunk/odom_from_start_position` | `std_msgs/msg/String` |
| 导航到 map 目标点 | `/local_nav/navigation_point` | `protocol/srv/NavigationPoint` |
| 高精度导航到点 | `/local_nav/navigation_point_precise` | `protocol/srv/NavigationPoint` |
| 停止导航 | `/local_nav/stop_navigation_task` | `protocol/srv/ServiceTrigger` |
| 重置规控 | `/local_nav/reset_navigation` | `protocol/srv/ServiceTrigger` |
| 启停安全遥操 | `/local_nav/safety_ctrl_locally` | `protocol/srv/ServiceSetBool` |
| 安全遥操速度 | `/local_nav/safety_ctrl_cmd_vel` | `geometry_msgs/msg/Twist` |

结论：已有接口可以支持连续轨迹和离散动作执行，推荐统一走导航规控的
`/trajectory_chunk`，不要直接发布 `/chassis/cmd_vel`。

#### 5.7.1 `trajectory_chunk` 格式

`std_msgs/String.data` 内是 JSON：

```json
{
  "timestamp": {"sec": 1786431231, "nanosec": 103807474},
  "chunk_id": 1,
  "poses": [[-2.04, 3.11, -1.23], [-1.90, 3.00, -1.10]]
}
```

每个 pose 为 `[x, y, yaw]`。默认按 map 坐标解释；调用下面的服务后按 odom 坐标解释：

```bash
ros2 service call /local_nav/trajchunk_by_odom \
  protocol/srv/ServiceSetBool "{data: true}"
```

模型输出是请求时 base 坐标下的累计点 `[forward,left]`。设请求对应 odom pose
为 `(x0,y0,yaw0)`，转换为 odom 点：

```text
x_odom = x0 + cos(yaw0) * forward - sin(yaw0) * left
y_odom = y0 + sin(yaw0) * forward + cos(yaw0) * left
```

轨迹 yaw 可由相邻转换后点的切线 `atan2(dy,dx)` 得到；末点沿用上一段 yaw。
发送时建议：

- 第一个 pose 放当前 odom pose，随后放模型前 9 个有效前视点。
- `chunk_id` 在一个任务内严格递增；新模型响应替换旧的未执行未来轨迹。
- timestamp 使用生成 chunk 时的 ROS clock。
- 所有值检查 finite、最大距离、点间距和曲率。
- 发轨迹前确认 `/local_nav/system_status` 不处于定位丢失、重定位或其他任务冲突状态。

命令行仅用于静态接口联调，真正发出后机器人会运动，必须架空轮或清空场地并有人工急停：

```bash
ros2 topic pub --once /trajectory_chunk std_msgs/msg/String \
  "{data: '{\"timestamp\":{\"sec\":1786431231,\"nanosec\":0},\"chunk_id\":1,\"poses\":[[-2.04,3.11,-1.23],[-1.90,3.00,-1.10]]}'}"
```

本轮只检查了 topic/service 类型和订阅关系，**没有调用切换服务，也没有发布测试轨迹**。

#### 5.7.2 连续轨迹执行

当 `command_type=trajectory`：

1. 丢弃 `[[0,0]]` 占位和非有限点。
2. 把累计 `[forward,left]` 转成请求时刻 odom 下的绝对 `[x,y,yaw]`。
3. 保留前 9 个有效前视点，添加当前 pose 作为轨迹首点。
4. 封装为递增 `chunk_id` 的 JSON，发布到 `/trajectory_chunk`。
5. 订阅 `/local_nav/system_status`：`33003` 表示跟线，`33006` 表示到达，`33004` 表示不可达。
6. 客户端自身仍以最终目标 XY 距离 0.5 m 为成功最高判据。

`command_type=plan_goal` 也可复用同一通路：把局部 `plan_goal` 转成 odom 目标后，由机器人现有局部规划生成短轨迹；或者转换成 map `PoseStamped` 调用 `/local_nav/navigation_point`。首版建议统一生成短 odom chunk，减少两套异步任务接口之间的状态竞争。

#### 5.7.3 离散动作执行

离散动作同样转换成短 odom 轨迹 chunk：

| 动作 | 短轨迹目标 |
|---|---|
| `STOP(0)` | 不发新 chunk，调用 `/local_nav/stop_navigation_task`，清空客户端命令队列 |
| `FORWARD(1)` | 从当前 odom pose 沿当前 yaw 前进 0.25 m |
| `LEFT(2)` | 保持 x/y，目标 yaw=`yaw0+15°` |
| `RIGHT(3)` | 保持 x/y，目标 yaw=`yaw0-15°` |
| 未确认的 `5` | 不执行，停车并报告 `UNSUPPORTED_ACTION` |

STOP 接口：

```bash
ros2 service call /local_nav/stop_navigation_task protocol/srv/ServiceTrigger "{}"
```

需要先用架空轮/空旷场地验证规控是否接受“同 x/y、只改变 yaw”的 chunk。如果不接受，LEFT/RIGHT 改用安全遥操闭环，但必须先调用：

```bash
ros2 service call /local_nav/safety_ctrl_locally \
  protocol/srv/ServiceSetBool "{data: true}"
```

然后以有限频率向 `/local_nav/safety_ctrl_cmd_vel` 发布角速度，并根据 odom 达到
±15° 后连续发布零速度再关闭安全遥操。该模式会停止导航规控，不能与
`/trajectory_chunk` 同时使用。模型客户端不应直接向 `/chassis/cmd_vel` 发布，因为现场已有多个 publisher，可能产生控制权竞争。

#### 5.7.4 执行模块状态机

```text
IDLE
  -> 收到 trajectory/plan_goal/action_sequence
  -> 校验定位、系统状态、时间戳和命令范围
  -> EXECUTING_TRAJECTORY 或 EXECUTING_DISCRETE

执行中：
  最终目标距离 <= 0.5 m -> stop_navigation_task -> SUCCESS
  模型步数 >= 100       -> stop_navigation_task -> FAILED/MAX_STEPS_TIMEOUT
  system_status=33004   -> stop_navigation_task -> FAILED/UNREACHABLE
  定位丢失/系统错误/HTTP watchdog -> stop_navigation_task -> FAILED
  用户急停              -> stop_navigation_task，清空所有模型命令
```

任何时刻只能有一个 command owner。`trajectory_chunk`、安全遥操和直接底盘速度三者禁止并发。

#### 5.7.5 正式客户端执行链路

执行代码已经合并到：

```text
deploy/internnav_client_realworld/robot_client.py
deploy/internnav_client_realworld/start_robot_stack.sh
```

`robot_client.py --mode navigate` 收到模型响应后立即执行，不再通过
`latest_state.json` 和独立 adapter 中转：

- `trajectory`：请求时刻 odom pose + 最多前 9 个局部点，转换为绝对
  `[x,y,yaw]` 后发布 `/trajectory_chunk`。
- `plan_goal`：转换为一段两点 odom chunk。
- `action_sequence`：`FORWARD=0.25 m`，`LEFT/RIGHT=±15°`；每次只执行序列首个
  动作，等待下一模型 step。
- `STOP`、空/非法命令、HTTP 或解析异常：取消当前导航任务。

客户端不发布 `/chassis/cmd_vel`。进入 `navigate` 时调用
`/local_nav/trajchunk_by_odom=true`，之后直接发布 `/trajectory_chunk`。
`latest_state.json` 只供 Dashboard 可视化和日志使用，不再参与控制。

启动 Dashboard：

```bash
cd /home/robot/internnav_client_v2
./start_robot_stack.sh --start-localization
```

该命令先确保 `xuehua_7F` 的 `/tracked_pose` 已发布，再幂等启动8092和8091。
定位已就绪时可省略 `--start-localization`。分项脚本分别为
`run_localization.sh`、`start_dashboard_8092.sh` 和 `start_viewer_8091.sh`。
8092页面已经集成 W/S/A/D 键盘遥控；显式点击“启用网页键盘”后才启动 ROS 桥，
松键、页面失焦或心跳中断约0.2秒时短暂发布零速度并释放速度话题，避免持续零速
覆盖轨迹控制器；模型导航运行时后端拒绝键盘控制。

7号机器人已将8092客户端注册为宿主机 systemd 服务
`internnav-dashboard-8092.service`。服务在开机后等待
`ex001_turind_3d-navigation-1` 容器就绪，再从挂载目录
`/opt/xr/turing/user_deploy/internnav_client_realworld` 启动 Dashboard；客户端异常
退出或导航容器重启时，systemd 会等待5秒并自动重新拉起。不要再依赖单独的
`nohup` 进程：`nohup` 只能跨 SSH 断开，不能跨 Docker 容器重启。

修改挂载目录中的 Python、HTML 或 `config.yaml` 后，无需重启导航容器，执行：

```bash
sudo systemctl restart internnav-dashboard-8092
systemctl status internnav-dashboard-8092
curl --noproxy '*' -fsS http://127.0.0.1:8092/healthz
```

查看实时日志及自动重启次数：

```bash
journalctl -u internnav-dashboard-8092 -f
systemctl show internnav-dashboard-8092 -p NRestarts
```

导航容器使用 `restart=unless-stopped`；其 Nav2 主进程或启动管道退出后，Docker
会自动重启容器。现场曾观察到 navigation 容器单独累计自动重启4次，且
`OOMKilled=false`，localization、perception 和宿主机均未同时重启，因此不是整机
重启或内存 OOM。旧 Docker event 未保留，无法进一步确认当时首先退出的具体
Nav2 节点。容器重启会杀掉普通后台客户端，但上述 systemd 服务会自动恢复8092。

在页面生成参考路径并点击“启动导航任务”后，模型输出默认下发。也可以直接运行
`run_client.sh --mode navigate --reference-path-json ...`。按 Ctrl+C 或页面“停止任务”
会调用 `/local_nav/stop_navigation_task` 后退出。不存在 dry-run 开关、执行确认口令、
独立执行进程或软件急停锁存。

**必要前提：启动导航任务前必须先确认模型服务 health 正常。** `service_url`
来自 `config.yaml`，需要在机器人导航容器内验证，而不是只在开发机本机验证：

```bash
cd /opt/xr/turing/user_deploy/internnav_client_realworld
MODEL_URL="$(python3 - <<'PY'
import yaml
print(yaml.safe_load(open("config.yaml", encoding="utf-8"))["service_url"])
PY
)"
curl --noproxy "*" -fsS --max-time 5 "${MODEL_URL%/}/api/health"
```

只有返回 `status=healthy` 且 `nav_service_ready=true` 后才点击“启动导航任务”。
若 health 超时或失败，先修复模型服务地址、端口、网络或模型进程；不要反复启动
机器人任务。模型不可达时客户端无法创建 session，历史版本曾在该阶段同步等待
HTTP 并造成网页画面停在旧帧。当前版本已把 session 初始化放到后台并设置短超时，
但模型 health 仍是正式测试的必要前提。

#### 5.7.6 键盘低速挪车

真机已有 `nav2_tools keyboard_teleop_controller`、`teleop_twist_keyboard` 和若干
标定脚本。当前保留的项目内简易挪车工具为：

```text
deploy/internnav_client_realworld/optional_tools/simple_keyboard_teleop.py
deploy/internnav_client_realworld/optional_tools/run_simple_keyboard.sh
```

它直接发布 `/chassis/cmd_vel`；按键释放超过短超时时间后自动归零。默认线速度
0.10 m/s、角速度 0.25 rad/s。

人工观察周围环境并站在实体急停旁，在交互终端运行：

```bash
cd /home/robot/internnav_client_v2
./run_simple_keyboard.sh
```

按键：`W/S` 前后、`A/D` 左右转、空格或 `X` 停止、`Q` 退出。SSH 窗口必须保持
前台，不能通过 nohup 运行。移动到空旷区域后先按空格，再按 Q，确认机器人停止。

### 5.8 已部署的 dry-run 客户端

目标机器人：

```bash
ssh xr@PRIVATE_NETWORK_HOST
# password: 123
docker exec -it ex001_turing-navigation-1 bash
```

容器内路径：

```text
客户端：/home/robot/internnav_client_v2
Miniforge：/home/robot/miniforge3
Conda 环境：internnav-client-v2
日志：/home/robot/logs/internnav_client_v2
```

Conda 使用清华 TUNA conda-forge 镜像；阿里云对应路径现场返回 404：

```text
channel_alias: https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud
```

客户端本地源码位于：

```text
deploy/internnav_client_realworld/
```

安全设计：当前版本没有导入 `Twist`、没有创建 publisher，只订阅传感器、调用 HTTP、解析并记录模型输出，因此不能驱动机器人。

查看参数：

```bash
cd /home/robot/internnav_client_v2
./run_client.sh --help
```

只检查相机和 odom，不访问模型：

```bash
./run_client.sh --mode observe
```

检查模型服务 health。先把 `config.yaml` 的 `service_url` 改成机器人可访问的
`http://<MODEL_IP>:44911`；若配置了反向隧道才使用 `127.0.0.1`：

```bash
./run_client.sh --mode health
```

只运行模型闭环但不执行输出：

```bash
./run_client.sh --mode navigate \
  --reference-path-json '[[1.0,0.0,0.0],[2.0,0.5,0.0]]'
```

`navigate` 仍是 dry-run：返回的 trajectory/plan_goal/actions 只写入 JSONL。正式接执行前，需要先完成消息队列时间同步、控制权仲裁和架空轮测试。

当前安全联调链路已经固定为：

```text
四路 RGB-D + odom -> HTTP init/navigate -> 解析 trajectory/plan_goal/actions
                   -> JSONL + debug_state + Web 可视化
                   -X-> ROS trajectory/service/cmd_vel（代码中不存在该出口）
```

这不是依赖配置项的软关闭：`robot_client.py` 没有创建 ROS publisher 或控制
service client。后续执行模块应作为独立 adapter 接入，架空轮验证前不得合并进
dry-run 客户端。

当前 `/home/robot/internnav_client_v2` 与 `/home/robot/miniforge3` 位于容器层，普通容器重启仍保留，但删除重建容器会丢失；正式固化应迁移到宿主机 bind mount 或制作新镜像。`/home/robot/logs` 已是宿主机挂载目录。

### 5.9 2026-08-11 dry-run 真机联调结果

已在 EX001 完成以下安全链路测试：

1. 收到 head/chassis 两组 RGB-D 和 `/odom`；图像尺寸分别包含 RGB
   `1280x720`、`640x480`，两路 depth 为 `320x200`。
2. 机器人通过 `http://PRIVATE_NETWORK_HOST:44911` 访问开发机 GPU 0 模型服务，health
   返回 `nav_service_ready=true`。
3. 创建固定 5 点参考轨迹 session 成功。
4. 短队列同步后实际送模 skew 为 `0.024 s`，连续完成 22 步推理。
5. 已解析并展示两类真实返回：`action_sequence/actions=[2]`，以及约 30 点的
   `trajectory`；同时收到 `pixel_goal` 和 mode。
6. 页面可读取四路图像、pose、参考路径、历史轨迹和模型未来轨迹；head RGB
   图片接口返回 HTTP 200。
7. 整个测试期间 `execution_enabled=false`，没有 ROS 控制 publisher/service
   client；停止接口返回 `robot_command_sent=false`。odom 始终为约
   `[-2.0446, 3.1085, 0]`，机器人未运动。

测试结束后已停止 navigate 子进程，debug dashboard 保留在 `8091`，当前状态为
`running=false`，可以从页面发起下一次 dry-run。相关日志：

```text
/home/robot/logs/internnav_client_v2/dashboard_8091_20260811.log
/home/robot/logs/internnav_client_v2/dashboard_client_20260811_151415.log
/home/robot/logs/internnav_client_v2/client_navigate_20260811_071418.jsonl
```

### 5.10 相机参数与仿真对齐

相机差异会改变“像素到空间射线”的映射和画面中地面的几何比例，直接影响
pixel goal、深度理解、局部轨迹方向以及模型对障碍距离的判断。主要分三类：

- 内参/FOV：同一像素在真机和训练数据中指向不同方向。
- 外参：相机高度和俯仰不同会改变地平线、可见地面范围和物体尺度。
- RGB-depth 未对齐：同一像素的颜色和深度不属于同一条空间射线。

2026-08-11 真机实测比较：

| 项目 | 真机 | CX002 仿真 | 结论 |
|---|---:|---:|---|
| chassis RGB | 640x480，fx=234.805 | 640x480，fx=235.313 | 内参很接近 |
| chassis 外参平移 | `[0.296,-0.014,0.166]` m | `[0.2956,-0.0135,0.1662]` m | 基本一致，不可动也无需调 |
| head RGB | 1280x720，fx≈719.3 | 640x480，fx≈482.4 | 必须按射线裁剪/缩放，不能直接 resize |
| head 外参平移 | 本次脚本读取约 `[0.164,0.000,1.651]` m | `[0.111,0.000,1.474]` m | Z 方向可由 lift 从 0.780 m 降至约 0.601 m 补偿；XY 仍不能靠 lift 修正 |
| head 视轴俯角 | 约 34.9° | 约 32.5° | 可用云台 pitch 提高约 2.4° |

`config.yaml` 已启用 pinhole 射线匹配预处理：根据真机和仿真 K，将四路图像
重采样到仿真 `640x480` 视场。RGB 使用 bicubic，depth 使用 nearest，避免深度值
被插值污染。畸变很小，当前没有再次去畸变。head depth 与 color 使用不同光学
模组，首版只匹配各自射线范围；正式执行前仍应打开/验证 Orbbec
`depth_registration` 或进行带外参的 depth-to-color 重投影。

相机校验/驱动脚本位于：

```text
deploy/internnav_client_realworld/camera_alignment/camera_alignment.py
deploy/internnav_client_realworld/camera_alignment/camera_alignment.yaml
deploy/internnav_client_realworld/camera_alignment/run_camera_alignment.sh
```

默认只读检查 CameraInfo、TF 和头部关节，不会移动相机：

```bash
cd /home/robot/internnav_client_v2
./camera_alignment/run_camera_alignment.sh
```

配置目标为 yaw=0、pitch=-0.0419 rad，速度 0.15 rad/s。2026-08-11 真机验证
EX001 的负 pitch 会抬高视轴：调整前旋转误差 `2.338°`，正向试调曾增至
`4.075°`，立即改为负向后降至 `0.375°`。只有清空头部周围、
人工观察且确认正负方向后才能显式执行：

```bash
./camera_alignment/run_camera_alignment.sh --apply
```

`--apply` 只调用 `/hal/head/pan_tilt_control`，并通过 `/head/joint_states` 验证到位。
真机进一步确认 `lift_joint` 是 Z 轴 prismatic joint，范围 `0–0.78 m`、调整前约
`0.77995 m`。根据调整 pitch 后的头相机高度约 `1.6529 m` 和仿真目标
`1.4743 m`，目标 lift 约为 `0.6014 m`。升降必须单独显式执行：

```bash
./camera_alignment/run_camera_alignment.sh --apply-lift
```

最初尝试 `/moveit_joint_position_request` 返回 `Moveit plan and execute Failed`，因为
当前机器人没有进入 MoveIt 控制模式。脚本已改为厂商 lift 专用通路：通过
`/controller_manager/switch_controller` 临时激活 `lift_absolute_movej_controller`，
以其内置 0.1 m/s 速度上限向 `/lift_position_controller/commands` 发布绝对目标，
到位后立即停用该 controller。它仍由 active `safety_controller` 的 chained
`lift_joint/position` 接口执行，不切换整个机器人控制模式。执行前必须确认升降柱、
双臂、线缆和头部上下空间无干涉。
脚本未收到 `--apply-lift` 时只读取 lift 状态，不会升降。lift 只能补偿 Z，高度
对齐后残余 XY 平移仍需真实动态 TF、机械调整或真机数据微调处理。

#### 当前相机姿态与驱动恢复（2026-08-18）

7 号机当前运行姿态为 lift `0.600 m`、head pitch `0.563995 rad`（约
`32.31°`）、yaw 约 `0°`。升降柱在宿主机通过现有脚本设置：

```bash
./open_lift_controller.sh enable
./open_lift_controller.sh set 0.6
```

相关控制/反馈话题：

| 功能 | ROS2 接口 |
|---|---|
| 头部 pitch/yaw 控制 | `/head_position_controller/commands` |
| 头部关节反馈 | `/head/joint_states` |
| lift 绝对位置控制 | `/lift_position_controller/commands` |
| lift 位置反馈 | `/lift/joint_states` |

奥比中光 DCW2（头部）与 Max Pro（底盘）共用
`/dev/shm/orbbec_device_lock`。若相机容器在运行但话题无发布者，必须在两容器
都停止后清除旧锁，并按“头部先、底盘后”启动：

```bash
docker stop ex001-head_camera-1 ex001-base_camera-1
rm -f /dev/shm/orbbec_device_lock

docker start ex001-head_camera-1
# 等头部驱动创建新锁后，从容器内修复权限
docker exec -u root ex001-head_camera-1 \
  chown xr:xr /dev/shm/orbbec_device_lock
docker exec -u root ex001-head_camera-1 \
  chmod 664 /dev/shm/orbbec_device_lock

docker start ex001-base_camera-1
```

在导航容器中确认四路话题的 `Publisher count` 均为 `1`：

```bash
docker exec -it ex001_turind_3d-navigation-1 bash
source /opt/ros/jazzy/setup.bash
source /opt/xr/bot/setup.bash

ros2 topic info /camera_head_front/color/image_raw
ros2 topic info /camera_head_front/depth/image_raw
ros2 topic info /camera_chassis_front/color/image_raw
ros2 topic info /camera_chassis_front/depth/image_raw
```

客户端使用固定的当前姿态外参；lift 或 head pitch 改动后必须重新读取
`base_link -> camera_head_front_{color,depth}_optical_frame` TF，并同步更新
`internnav_client_realworld/config.yaml`，否则 local target 投影和深度过滤会偏移。

## 6. 真机调试界面与一键启动

调试界面复用 `viewer`，使用 `0.0.0.0:8091`；ROS/模型客户端后端使用 `8092`。
浏览器只访问 `http://<机器人IP>:8091`，viewer 通过同源代理访问 8092；模型服务仍为
开发机 `44911`，三者相互独立。`8090` 已由 Lichtblick 占用。
viewer 的“新连接”填写机器人 IP `PRIVATE_NETWORK_HOST`、端口 `8092`；不要把网页端口
`8091` 填入连接端口。8092 已实现 viewer 使用的 monitor snapshot、地图和相机兼容接口。

界面至少提供两个视图模式：

- **第一视角**：同时查看 head RGB、chassis RGB/Depth，叠加 pixel goal、离散动作和当前命令状态。
- **上帝视角**：加载占据栅格地图，显示 Nav2 compute-only 全局参考路径、机器人当前位置和朝向、机器人已经走过的实际轨迹，以及模型当前输出的未来轨迹。历史实线，模型未来轨迹使用虚线，并在每次模型响应后实时替换。

界面必须有两个互相独立的控制按钮：

- **一键启动**：必须先检查模型 health、机器人连接和传感器时间戳，规划/确认参考路径，创建 session 后启动任务；模型 health 失败时不能进入正式导航。
- **机器人停止**：不等待 HTTP，直接向机器人安全节点发送 stop；清空 MPC、局部规划和离散动作队列，并保持零速度锁存，直至人工再次启动。

当前真机界面：

```text
deploy/internnav_client_realworld/debug_dashboard.py
deploy/internnav_client_realworld/run_dashboard.sh
```

在机器人容器中一键启动 viewer 与后端：

```bash
cd /home/robot/internnav_client_v2
./start_robot_stack.sh
```

机器人上的 `8090` 已由 Lichtblick 使用，因此本界面固定使用 `8091`。浏览器打开
`http://PRIVATE_NETWORK_HOST:8091`；`127.0.0.1` 仅能在机器人/容器内部访问。界面的一键
页面“仅规划”只调用 Nav2 `/compute_path_to_pose`，不会调用 `/navigate_to_pose` 或
`/local_nav/navigation_point`，也不会发布速度/轨迹；原始路径显示在地图上，并从原始
路径已有顶点中按等弧长选取默认 5 个参考点。只有点击“执行模型轨迹”才会创建正式
`navigate` 子进程并单独保存日志，模型输出会直接发布到
`/trajectory_chunk/odom_from_start_position`。停止按钮终止客户端并调用
`/local_nav/stop_navigation_task`；现场实体急停仍是最高优先级保护。

最小可用界面建议包含：

1. 地图上点选目标，或手工输入世界坐标/目标类别。
2. 显示全局 A* 原始路径及 3 m/固定点数采样后的参考点；允许人工确认后创建 session。
3. 同时显示 head RGB、chassis RGB；可切换对应 depth 伪彩色图，并支持第一视角/上帝视角切换。
4. 在 chassis 图上叠加 `metadata.pixel_goal`，并显示 sentinel/离散动作解释。
5. 在上帝视角中用实线显示已经走过的实际轨迹，用虚线显示当前模型输出的未来 `trajectory`；同时叠加 `plan_goal`。
6. 显示 `session_id`、`step_id`、`command_type`、`mode`、`actions`、推理延迟、图像/pose 时间差和 HTTP 状态。
7. 提供一键启动、创建/重置 session、暂停推理、机器人停止、保存当前帧和导出完整日志按钮。

当前版本已实现四路图像、模型字段、pixel goal、参考/历史/未来轨迹、地图选择、
目标辅助、一键启动和停止任务。创建 session 随一键启动完成；截图导出暂未实现。

2026-08-11 根据真机调试反馈，界面已调整为：

- 默认始终显示 chassis RGB，并把 `pixel_goal` 直接画在同一张图上。
- 默认始终显示栅格地图；head RGB 和两路 depth 默认隐藏，通过复选框打开。
- 地图同时显示蓝色 A* 参考路径、绿色已走轨迹、黄色虚线模型未来轨迹、机器人和目标点。
- 地图下拉框读取容器地图，当前配置固定为 `xuehua_7F`，不再要求用户上传图片。
- 支持地图点击目标，以及输入机器人坐标系 `[forward,left]` 目标。
- 停止任务会终止客户端并调用 `/local_nav/stop_navigation_task`；正式流程不再维护
  独立 safety adapter、dry-run 开关或软件急停锁存。

容器现有地图：

| 地图 | 文件 | 分辨率 | origin | 尺寸 |
|---|---|---:|---|---:|
| `7FF` | `/opt/xr/turing/map_data/7FF/2d_map/map_2d.yaml` | 0.04 m/px | `[-11,-18,0]` | 800x1300 |
| `xuehua_7F` | `/opt/xr/turing/map_data/xuehua_7F/2d_map/map_2d.yaml` | 0.04 m/px | `[-13,-33,0]` | 1625x1875 |

地图必须是 ROS map YAML，至少包含 `image`、`resolution`、`origin`、`width`、
`height`，图像当前支持 PGM。页面后端将 PGM 转为 PNG，并依据 origin/resolution
完成像素与 map 世界坐标互转。

重要限制：现场 `/tracked_pose` 目前没有数据，当前客户端 pose 属于 `odom`，不能
冒充 map 坐标叠加。界面始终显示真实栅格图，但在定位未就绪时禁用地图点选/A*，
并用独立 Ego 画布显示机器人相对任务起点的位姿、已走轨迹、目标和模型未来轨迹。
取得 map pose 后，地图点击、A* 和三类轨迹叠加会自动开放。不得靠手工偏移
“看起来对齐”。

仓库已有 `deploy/eval_dashboard.py`、`deploy/inference_debug_viz.py` 和
`scripts/realworld/visualize_realworld_session.py` 可复用可视化逻辑，但当前没有满足上述完整闭环的现成真机 UI。

### 6.1 现场定位、地图与三相机确认（2026-08-11）

- 当前地图记录：`/opt/xr/turing/task_manager/cur_map.json` 为 `xuehua_7F`。
- 定位使用公开接口 `/local_nav/start_global_local`，传入 `map_name: xuehua_7F`、
  `use_init_pose: false`。当前 SDK 调用返回 `success=False`，但模块状态进入 4（全局
  重定位）后一直停在 `initializing`，`/tracked_pose` 无数据。
- 已定位根因：`/ms_lams_node` 订阅 `/livox/lidar` 的
  `livox_ros_driver2/msg/CustomMsg`，而现场唯一激光发布者
  `/livox_lidar_publisher` 发布 `sensor_msgs/msg/PointCloud2`。消息类型不匹配，定位
  无法消费激光。切换驱动 `xfer_format` 前必须评估所有点云订阅者，不能在机器人
  运行中盲目修改。
- `run_localization.sh` 和 `start_robot_stack.sh` 已默认使用 `xuehua_7F`。
- 客户端优先使用 `/tracked_pose` 作为 map pose，同时保留同步 `/odom`；模型局部
  轨迹作为 Ego 点发布到 `/trajectory_chunk/odom_from_start_position`，每个模型
  chunk 使用 `chunk_id=0` 记录当前起点。

机器人实际存在三台前向 RGB-D 相机：

| 相机 | RGB topic | 当前光心高度（相对 `base_link`） | 模型用途 |
|---|---|---:|---|
| Head | `/camera_head_front/color/image_raw` | 1.484 m | 主视角 RGB-D |
| Chest | `/camera_chest_front/color/image_raw` | 1.166 m | 当前模型不使用 |
| Chassis | `/camera_chassis_front/color/image_raw` | 0.166 m | chassis/BEV RGB-D、pixel goal |

头部高度随升降关节变化；上述为本次实时 TF 值。仿真目标头部光心约 1.474 m，
当前误差约 1 cm；胸部和底盘相机为固定安装，其中底盘相机与仿真外参基本一致。

## 7. 错误处理和安全要求

- HTTP 400：参考路径或任务字段错误，不重试，回到任务初始化。
- HTTP 404：session 不存在，停车并重新初始化会话。
- HTTP 503：模型尚未加载完成，停车并轮询 health。
- HTTP 500/超时/断网：立即使当前命令失效并停车；有限次数退避重试，禁止无限沿旧轨迹行驶。
- 每条命令绑定请求图像时间戳和 pose；收到乱序旧响应必须丢弃。
- 本地避障、急停、碰撞检测和速度限制优先级高于模型输出。
- debug 初期限制线速度、角速度和测试区域，并安排人工急停。

## 8. 推荐联调顺序

1. 确认机器人、ROS2 容器、四路相机 topic、TF 和底盘控制 topic。
2. GPU 开发机启动默认双系统服务，机器人只测 `/api/health` 网络连通。
3. 离线录制一组同步 RGB-D/pose，验证 Base64、depth 毫米单位和接口响应，不控制机器人。
4. 调试 UI 选点，检查 A* 参考路径采样、坐标系转换、pixel goal 和轨迹叠加。
5. 架空轮/低速模式验证 STOP、左转、右转、前进和连续轨迹分派。
6. 空旷区域测试 MPC 前 9 点滚动跟踪及超时停车。
7. 再开启完整导航，并保存请求、响应、TF、图像和 cmd_vel 以便回放。

## 9. 当前代码层面的待办

机器人侧上线至少涉及：

1. 新增 ROS2 v2 客户端：适配 `/api/init_session`、`/api/navigate` 和双相机。
2. 扩展 `client_profiles.py`：四路 topic、相机标定、frame、动作步长和速度限制。
3. 增加 A* 路径的 3 m/固定点数弧长采样器。
4. 增加严格的 `command_type` 分派、单点轨迹处理、MPC 前 9 点策略和 watchdog。
5. 将服务端写死相机参数改为配置文件/启动参数。
6. 增加 session 删除/TTL，以及可选鉴权。
7. 将 dry-run debug UI 的地图点选接到机器人已有 A* 规划接口，并在执行阶段接入独立急停 adapter。

完成第 1 步前，旧 `scripts/realworld/http_internvla_client.py` 不能作为本文服务的正式客户端。
