# EX001 MCAP → InternNav v2.1 Episode

交付版本：2026-10-12。本文与同目录的 `mcap_to_episode.py`、`test_mcap_to_episode.py` 配套，替代早期“MCAP → 质检交换包”的说明。

本交付包内的 `mcap_to_episode.py` 使用平台当前 `mcap_to_internnav.py` 的转换实现；工程原目录中的同名旧质检工具仍是旧格式，不要混用。请下载完整 ZIP 并解压，保留同级 `internnav_*.py` 和 `vendor/`，只复制主脚本不能运行。

## 1. 与仿真数据如何对齐

本版复用 NavArena 的 InternNav v2.1 导出定义，固定上游提交为 `fbc4186a5a160e7ffa9522e51c5f1e64acfe9831`。来源及许可证见 `vendor/navarena_provenance.json`、`vendor/NAVARENA_LICENSE`。这是可复现的已核验版本，不代表自动跟随上游最新分支。

真机与该版本仿真导出使用相同的 Parquet 字段名称、类型、状态向量顺序及媒体路径约定，可供适配该 schema 的数据读取器读取。使用 EX001 实际 CameraInfo、TF 和里程计，不复制 EX002 仿真的相机参数。

当前明确支持的训练能力为 `continuous_control_bc`（连续控制行为克隆）。格式对齐并不补齐仿真独有的真值：物体三维坐标、像素目标、测地距离、专家规划等仍可能缺失；ObjectNav 点击目标且同帧几何条件满足时，会额外生成经过审计的 odom 坐标。训练端必须选择已有的输入与监督，并按元数据处理不支持的字段；尚未完成任意下游训练器的端到端兼容验证。

## 2. 安装与运行

已在开发机 Python 3.10 环境核验依赖版本；版本清单见 `requirements.txt`。建议使用独立环境：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest -v test_mcap_to_episode
```

安装包名为 `mcap-ros2-support`，Python 导入名为 `mcap_ros2`。本版必需 `pyarrow`，不会在缺少它时降级输出 JSON 训练包。OpenCV 用于有畸变相机的深度配准。

如果源 `episode.json` 已有有效的 `task_type`（`PointNav` 或 `ObjectNav`）和 `instruction`，整段转换可运行：

```bash
python mcap_to_episode.py \
  --session /path/to/recording \
  --output /path/to/new_empty_episode
```

默认 5 Hz、不限帧数、保留所有实际存在的相机图像话题，并生成 Parquet。原始录制的 `task_type` 如果还是 `MobileManipulation`，必须提供审核后的任务段快照，不能直接使用上面的两参数命令。

推荐对质检完成的单个导航段转换：

```bash
python mcap_to_episode.py \
  --session /path/to/recording \
  --output /path/to/new_empty_episode \
  --annotation-file /path/to/reviewed_segment.json \
  --start-seconds 10.0 \
  --end-seconds 80.0 \
  --sample-hz 5 \
  --max-frames 0
```

`reviewed_segment.json` 最小示例（文本仅为示例，需替换为实际复核结果）：

```json
{
  "task_type": "ObjectNav",
  "instruction": "导航到零食架前",
  "manipulation_instruction": "拿取指定零食",
  "qc_annotation": {
    "category": "SnackRack",
    "category_id": 135
  }
}
```

PointNav 不需要物体类别。`manipulation_instruction` 单独保存；它不会扩展导航视频区间，也不会自动生成机械臂动作监督。平台会自动生成审核快照，质检人员无需手写 JSON。独立脚本本身不会核实审批状态，成功退出不能代替人工质检。

参数说明：

| 参数 | 当前行为 |
| --- | --- |
| `--session` | 包含 `episode.json` 和 `raw/bag/*.mcap` 的已关闭录制目录 |
| `--output` | 源目录之外的空目录或新目录；也不能是源目录的祖先目录 |
| `--start-seconds / --end-seconds` | 相对整包最早日志时间的导航边界；默认整段 |
| `--sample-hz` | 默认 5，必须大于 0；不支持旧版的 `0=保留全部原帧` |
| `--max-frames` | 默认 0，不限帧数；正数只截取开头的有限帧，供检查使用，正式转换保留 0 |
| `--sync-tolerance-ms` | 默认 60，支持范围为 `(0, 60]` |
| `--min-duration-s` | 同步后片段时长下限，默认 5 秒 |
| `--min-path-length-m` | 轨迹长度下限，独立脚本默认 1 米；平台已审核 ObjectNav 使用 0，PointNav 使用 1 |
| `--all-images / --parquet` | 接受这两个兼容参数；当前始终保留实际存在的图像话题并生成 Parquet，省略也会执行 |

已审核且允许短距离的 ObjectNav 可在命令中加 `--min-path-length-m 0`。同步保留比例仍须至少 95%。正数 `max-frames` 截断会使导航终点变成截取片段的终点，不适合正式成品；需要提取真实子任务时，应使用审核边界。

旧版的 `--camera-topic`、`--primary-image-only`、`--all-topics`、`--include-topic`、`--no-parquet` 和 `--jsonl-only` 不属于本版接口。不要把旧命令整段复制到新脚本。

## 3. 输出结构

```text
episode/
├─ meta/
│  ├─ info.json
│  ├─ episode.json
│  ├─ episodes.jsonl
│  ├─ episodes_stats.jsonl
│  ├─ tasks.jsonl
│  ├─ camera_config.json
│  ├─ camera_poses.parquet       # 有可解析相机位姿时生成
│  └─ reference_paths.parquet
├─ data/chunk-000/
│  └─ episode_000000.parquet
├─ videos/chunk-000/
│  ├─ observation.images.rgb.<camera>/episode_000000_<frame>.jpg
│  └─ observation.images.depth.<camera>/episode_000000_<frame>.png
└─ qc/report.json
```

一次转换对应一个审核导航段、一个 Parquet。相机名称优先来自实际图像 `frame_id`；相同名称会消歧，避免两路相机互相覆盖。新版本不再生成旧版的逐帧 JSON/JSONL、`data/episode.json`、`topics.json` 或 `manifest.json`；平台的发布索引由工作进程单独维护。

## 4. 主要字段与真实含义

| 字段 | 类型／语义 |
| --- | --- |
| `observation.state` | 固定 `float32[9]`：`[x,y,z,qx,qy,qz,qw,v,w]`；位置单位米，坐标系为 ROS `odom`，四元数按 xyzw 顺序 |
| `action.continuous` | 固定 `float32[2]`：`[linear.x, angular.z]`，单位 m/s、rad/s，来自插值后的 `odom.twist` |
| `action` | 上游根据速度／位姿生成的离散兼容标签；不代表采集时录到了人工专家离散动作 |
| `timestamp` | 首个保留 RGB 帧起算的相对秒数；不是 Unix 纳秒时间 |
| `frame_index / episode_index / index / task_index` | 与上游一致的帧、episode 和任务索引 |
| `pose.<camera>` | 每帧 `T_odom_camera`，4×4，相机光学坐标 +z 向前、+y 向下 |
| `nav_goal_*` | 审核导航段最后保留位姿推导的导航停止点，来源为 `reviewed_segment_endpoint_inferred` |
| `goal_*` | PointNav 使用上述记录终点；ObjectNav 保存目标类别，点击目标且几何条件满足时三维点另存为 `object_world_coordinate` |
| `reference_paths.parquet` | 实际记录轨迹 `[x,y,z,t]`；`reference_path_source=recorded_odom`、`reference_path_planner=none` |

图像、里程计和动态 TF 使用有效的消息时间戳，缺少时回退 MCAP 日志时间；图像按时间容差匹配，里程计位置／速度插值，四元数归一化。主表没有旧版的 `timestamp_ns` 列；可解析相机的绝对图像时间见 `meta/camera_poses.parquet.timestamp_ns`。

媒体约定：RGB 输出 JPEG（有效原始 JPEG 保留原字节，其他支持的 RGB 格式会转码）；深度输出 `uint16` PNG，单位毫米，0 表示无效值。`32FC1` 米制深度会换算为毫米，不做逐张亮度归一化。图像文件路径按 `info.json` 的模板定位，不依赖旧版 `observation.images` JSON 字段。

16 位毫米深度在普通看图软件中可能偏黑：室内距离只占 0–65535 满量程的一小部分。配准到 RGB 的深度保留有效实测点的稀疏投影，不填补空洞；深度分辨率低于 RGB 时，图中会有较多无效黑色像素。可打开任务包内 `qc/depth_preview/index.html` 离线对照 RGB，或查看其相机子目录中的彩色 PNG。预览采用固定 **200–5000mm** 色阶，方块内取最小正深度仅用于显示缩略；训练 PNG 的数值保持不变。0 表示无效，65535 仍是有效毫米值；彩色预览不能用于训练或定量测量。

## 5. 相机外参与 null

当前实现同时解析 `/tf_static` 和 `/tf`，按每帧时间计算相机位姿，并保存可追溯的 `base_pose`、`extrinsic` 和 `pose` 到 `meta/camera_poses.parquet`。

- 已核实的 EX001 头部冲突策略为 `ex001_head_verified_v1`，只匹配已确认的录制 TF 特征，保留选择记录；不会对任意未知冲突强行选一个值，也不套用 EX002 标定。
- 运动相机可能在 `camera_config.json` 中显示 `extrinsic: null`、`pose_mode: dynamic_tf`。此时应读取逐帧外参表，不能理解为位姿一定缺失。
- 确实没有可用标定的辅助相机位姿保留 4×4 嵌套 null，并在报告中说明。已建立动态链的相机若某帧 TF 不可用，剔除该帧并记录原因，不沿用第一帧位姿或填造矩阵；最终可用率仍须至少 95%，且至少保留两帧，否则转换报错。
- 内参及深度到 RGB 的相对 TF 可确认时，按真实几何配准深度并标记 `registered_to_rgb`；否则保留 `native_unregistered` 原生深度与原尺寸。训练端必须检查该标记，原生深度不能直接按 RGB 像素取值。

## 6. 缺失监督与训练使用范围

以下值保留缺失语义，不能当作真实训练标签：

- RGB 回放图像可点击一次记录 ObjectNav 目标像素；转换器只把该点击匹配到同一保留帧，并写入 `goal.<camera>` 与 `relative_goal_frame_id.<camera>`。点击不代表自动识别物体，时间、相机和像素越界或无法匹配时会明确保留为不可用。
- 当对应相机有 `registered_to_rgb` 深度、内参和该帧 `T_odom_camera` 时，转换器会在 `meta/object_points.jsonl` 写入点击像素、实际深度像素、深度值、相机坐标和 ROS `odom` 世界坐标（米）；`meta/episode.json` 同步记录 `object_world_coordinate`。原生未注册深度、缺失位姿或深度空洞无法可靠计算时不猜坐标，并在 `pixel_goal_provenance.world_coordinate_reason` 记录原因。
- `lidar` 的 36 维零向量：schema 占位，报告中仍标记缺失，不能当作真实激光观测。
- `remaining_geodesic_dist_to_goal`、`clearance_m` 等未知量保留空值；ObjectNav 的真实目标位置也可能为空。
- `arrive/done` 的末帧标记以及 `terminal_reason=inferred_reviewed_segment_end` 来自审核段终点，不是额外测得的到达信号。
- `reference_paths` 是走过的轨迹，不能当作已验证的专家最优路径。`critic_weight=0`；`trajectory_source=recorded_odom` 表示轨迹来源，不表示自主导航或人工遥控模式。

`info.json` 的 `navarena_extensions`、`meta/episode.json` 和 `qc/report.json` 声明 `training_capabilities=["continuous_control_bc"]`。`training_ready=true` 仅对该范围有效。与仿真混合训练时，应统一选择相机、任务和有效监督；若训练器必需像素目标、测地距离或专家路径，应先补标或调整读取配置，不能直接把占位值送入相应损失计算。

## 7. 失败处理与报告

脚本检查 MCAP 首尾标记、Summary、话题类型一致性，并在结束时复查源文件大小和修改时间。原始 MCAP 与源 `episode.json` 只读；输出必须独立。

解码失败、帧同步不足、时长／轨迹不足或最终 schema／媒体验证失败，进程非零退出；可能留下输出中间文件，且不保证生成 `qc/report.json`。不要凭目录存在或一份报告就认定转换完成，需检查退出码并通过 `validate_export`：

```bash
python -c "from internnav_validation import validate_export; print(validate_export('/path/to/episode'))"
```

成功报告包含帧数、时长、轨迹长度、同步率、源文件信息、标定问题、缺失字段和训练能力。`quality.sync_ratio` 是图像与里程计同步率，`quality.usable_ratio` 还计入动态 TF 可用性；`dropped_by_reason`、`dropped_frame_details` 记录剔除原因和原始时间戳。审核边界严格限制主相机输出锚点，其他图像保留边界前后已读取的 1 秒候选上下文，再按原有 60 ms 消息时间容差匹配，避免把传输延迟误判为缺帧。这里的 `decode_error_count=0` 针对本转换器实际读取的图像／里程计／标定／TF，不代表已检查包内全部 ROS 话题，也没有按一张预期相机清单检查缺席话题。全量录包质检仍由平台负责。

## 8. 平台归档与覆盖

平台质检完成后先转换到中间目录，验证成功再更新稳定成品。归档根目录为：

```text
/opt/vln-data/SHARE/flash/vln-episodes/
├─ PointNav/<原始录制日期 YYYYMMDD>/<任务包>/
└─ ObjectNav/<原始录制日期 YYYYMMDD>/<任务包>/
```

日期按原始录制时间转换为北京时间；每个审核导航段独立成包。重新质检转换成功后更新同一任务的稳定路径，当前有效成品以根目录 `ready.json` 的 `recordings[].datasets[].path` 为准。

独立命令只写入指定 `--output`，不会自动分配日期目录、覆盖已有成品、修改权限、写入 `ready.json` 或代替平台审批。手动转换请使用新的空输出目录。

## 9. 本次交付与验证

三个主要文件为 `mcap_to_episode.py`、`test_mcap_to_episode.py`、本文。完整 ZIP 还包括四个 `internnav_*.py` 模块、固定上游 schema／来源／许可证和依赖清单，不包含原始录包、账号或密钥。

本次在当前平台实现基础上修正了两个命令行问题：有限帧检查不再把尚未处理的帧计为同步失败，并明确记录 `truncated_by_max_frames`；超过 60 ms 的同步容差在参数解析时直接拒绝。默认不限帧数的正式转换方式不变。

测试使用合成的真实 ROS 2 MCAP 覆盖：与固定上游 Arrow schema 一致、9 维状态／2 维动作、里程计插值、JPEG 原字节、毫米深度、动态 TF 逐帧位姿、TF 缺口拒绝、未知监督保留、操作文本分离、源目录保护、损坏录包拒绝、帧数限制及默认命令。测试只操作临时夹具，不修改生产数据。

2026-10-12 验证结果：交付测试 `Ran 16 tests — OK`。另用交付包中的校验器只读检查了真实案例“L型转弯” `702_20261004_101935_89cfc0f4` 的已有 PointNav 成品，650 帧通过 schema、媒体及位姿一致性校验。这不等同于完成下游模型训练测试。
