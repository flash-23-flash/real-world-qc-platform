# 机器端录制服务一键部署

本指南把已有 ROS2 机器部署成可通过浏览器控制的录制端。安装入口是 [`scripts/deploy_robot_recorder.sh`](../scripts/deploy_robot_recorder.sh)，安装逻辑在 [`ops/robot_deploy.py`](../ops/robot_deploy.py)。部署成功后服务常驻并随主机启动；开始录制、停止录制和填写任务结果仍由操作员在网页上完成，安装不会发出机器人运动命令。

## 1. 新机器最短启动流程

在机器的 Linux **宿主机**上，以有 sudo 权限的操作员账号执行。先确认厂商相机、TF、里程计等 ROS2 服务已经按厂商说明启动。

```bash
git clone https://gitlab.x2robot.com/vln-research/real-world-collection/real-world-data-collection.git
cd real-world-data-collection

# EX001 示例：431 必须替换为这台机器的唯一 ID。
sudo bash scripts/deploy_robot_recorder.sh --robot-id 431 --model ex001 --local-only
```

GitLab 认证使用终端提示或已有凭据管理器，不要把口令放进 clone 地址。已经有本仓库时进入该目录，更新代码后执行部署命令即可。

浏览器打开 `http://机器IP:8081/`。默认监听 `0.0.0.0:8081`，应通过受控内网访问，不要直接暴露到公网。默认录制目录是 `/var/lib/vln-recorder/recordings`；如果数据盘位于 `/data`，首次部署推荐明确指定目录：

```bash
sudo bash scripts/deploy_robot_recorder.sh \
  --robot-id 431 --model ex001 --local-only \
  --output /data/vln-recordings
```

`--local-only` 明确表示只保存本机录制，不启动回传 worker。新机器没有平台凭据和回执公钥时先使用这个模式，后续按第 5 节启用回传。

## 2. 运行条件与只读预检

安装脚本面向使用 systemd 的 Linux 宿主机，需要 Bash、Python 3.10 或更新版本、sudo 权限及机器现有的 ROS2/rosbag2 环境。安全停止要求内核支持 pidfd（Linux 5.3 或更新版本），用来避免误杀重复使用了同一 PID 的其他进程。Python 依赖安装需要能访问配置的 pip 源。默认使用 MCAP，ROS2 环境中必须有 rosbag2 MCAP 存储插件及所录话题对应的消息包。

脚本会检查路径、端口、Python/ROS2 依赖以及容器配置等；缺少条件时输出原因并停止。先运行完全相同参数并加 `--check-only`，可以只检查、不安装、不启动服务：

```bash
sudo bash scripts/deploy_robot_recorder.sh \
  --robot-id 431 --model ex001 --local-only \
  --output /data/vln-recordings --check-only
```

安装器不会安装或替换厂商 ROS2、机器人驱动、相机驱动或消息包。回传依赖使用独立 Python venv；如果录制网页缺少 PyYAML，使用独立依赖目录，不修改系统 ROS2 的 Python 包。厂商依赖缺失时先按机器对应版本补齐，再重新部署。

ROS2 或厂商环境不在标准位置，或者使用了指定的 DDS domain/RMW 时，显式传入与现有驱动一致的值：

```bash
sudo bash scripts/deploy_robot_recorder.sh \
  --robot-id 431 --model ex001 --local-only \
  --ros-setup /opt/ros/humble/setup.bash \
  --robot-setup /opt/xr/bot/setup.bash \
  --ros-domain-id 0
```

需要指定 RMW 时追加 `--rmw-implementation rmw_cyclonedds_cpp` 等实际已安装的实现；不要因为示例而切换正在使用的 DDS 实现。只在 shell 中执行 `export` 不足以保证 systemd 服务获得同样配置，应使用部署参数保存配置。

原生部署默认以执行 sudo 的操作员账号运行；如果从 root 终端执行，可使用 `--user` 指定已有的服务账号。指定账号必须具有数据盘和设备所需权限。

## 3. ROS2 位于厂商 Docker 容器的机器

此时仍从宿主机运行部署脚本，追加 `--container` 指定**已存在并运行**的 ROS2 容器。不要在没有 systemd 的容器 shell 中运行宿主机安装脚本。

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}'
docker inspect ros2 --format '{{.HostConfig.NetworkMode}} {{json .Mounts}}'
```

容器需使用 host 网络，并通过可写 bind mount 让安装目录和录制目录在宿主机、容器内以**相同绝对路径**可见。例如，宿主机的 `/opt/vln-recorder` 和 `/data/vln-recordings` 分别映射到容器内同名目录；父目录的同路径挂载也可用于覆盖这两个目录。仅有容器可写层或 Docker 命名卷不等价于上述 bind mount。

```bash
sudo bash scripts/deploy_robot_recorder.sh \
  --robot-id 431 --model ex001 --local-only \
  --container ros2 --output /data/vln-recordings
```

安装器会检查容器与挂载条件，不会创建、重启或改写厂商容器。条件不满足时，先由机器维护人员安排容器配置；不要为安装录制服务直接重建正在承载机器驱动的容器。容器模式使用该容器配置的默认用户，相关挂载目录必须允许此用户写入。

systemd 在宿主机管理录制服务，录制进程通过现有容器运行。主机重启后，厂商容器及驱动也需要按其原有方式自动恢复；安装录制器不替代厂商驱动的启动管理。

## 4. EX001 / EX002 和录制验收

`--model` 必须显式指定，不根据“当时有没有发现相机”猜测机型。EX001 使用 EX001 话题配置；EX002 使用 EX002 配置，包括头部相机的 `/camera/head_left_eye/image_compressed/h26x` 等话题。

EX002 的部署示例：

```bash
sudo bash scripts/deploy_robot_recorder.sh \
  --robot-id ex002_05 --model ex002 --local-only \
  --output /data/vln-recordings
```

其中 `ex002_05` 只演示 ID 格式，实际部署使用机器登记的唯一 ID。如果 ROS2 在 Docker 内，再按第 3 节追加容器参数。

完成安装后按以下顺序验收：

1. 运行 `sudo vln-recorderctl status`，确认服务 active；打开网页确认机器 ID、机型对应的话题列表和磁盘状态正确。
2. 在网页选择本次任务需要的话题，执行话题校验。校验时厂商驱动必须已经运行；必选话题未收到消息不能开始录制。导航使用的 RGB、深度、CameraInfo、odom、TF 等是否齐全，按任务要求逐项核对，不能只看网页能够打开。
3. 在操作员现场确认后录制一段短样例，正常停止并填写任务结果，等待封包与校验结束。检查录制目录中的 `episode.json`、`raw/bag` 和 `LOCAL_READY`。
4. 使用对应机型转换脚本验证该短包。图像同步、TF 时间差、标定和深度配准质量依赖机器实时数据，安装成功或话题有消息都不能代替这一项验收。

部署检查和自动化测试只验证软件安装与启动流程，不代表已替任何新机器完成现场相机、同步和 TF 验收。安装器不会自动开始真实录制。

### DAgger 录制和回传策略

选择 DAgger 后必须选择本次接管原因，才能开始录制：

1. 即将碰撞：`imminent_collision`。
2. 偏航：`heading_deviation`。
3. 轨迹不合理（类似 S 型）：`unreasonable_trajectory`。
4. 脱困（已发生碰撞）：`collision_recovery`。

网页限制和后端请求校验同时生效；直接调用录制接口也不能绕过原因校验。原因写入本条录制的元数据，供回传后展示与统计。仍需选择任务、填写指令，并通过话题和磁盘检查；选择原因不代表其他录制条件已经满足。

**新的 DAgger 默认只保存在机器本地。** 即使使用第 5 节配置普通录制自动回传，DAgger 也会显示“仅保存在本地”，不会自动上传或清理。安装器在当前运行版本目录创建 `return_policy.json`，其中 `dagger_mode` 为 `local_only`；`--local-only` 则表示所有类型均不启动回传 worker，这两个概念不同。

更新部署会保留原策略生效时间和已明确放行的列表，不会通过重置时间将之前暂存的 DAgger 自动释放。输出目录改变或原策略无效时，更新会报错并保留现有服务。

需要回传指定 DAgger 时，由维护者在安装目录的 `deployment_state.json` 查到当前 `release`，编辑该版本下的 `return_policy.json`：在 `manual_release_sessions` 数组增加此条录制相对 `output_root` 的目录路径。必须是实际目录，不是录制标题；例如实际结构为 `raw/431/2026-11-10/dagger_...` 时填完整相对路径。保留原 `effective_at`、`output_root`、其他列表及文件读权限，勿改动签名原包或伪造回执。

回传 worker 每轮读取策略，无需重启录制服务。只有已启用普通回传、封包完成且未被其他进程占用的指定录制会继续上传；放行不会跳过独立校验和签名回执保护。策略 JSON 格式出错时 DAgger 会继续留在本地，页面显示策略异常。可先使用 `python3 -m json.tool /实际版本目录/return_policy.json` 检查语法。

## 5. 开启自动回传

自动回传需要平台分配的 MinIO 凭据和用于验证 CPFS 回执的 **Ed25519 公钥**。GitLab 登录口令不能用作回传凭据，回执私钥也不应放到机器人上。

将平台提供的私有 JSON 文件放在仅操作员可读的绝对路径，例如 `/home/xr/.config/vln/minio.json`，设为权限 `600`。文件仅支持以下字段，值使用字符串，`MINIO_SECURE` 也可使用 JSON 布尔值：

```json
{
  "MINIO_ENDPOINT": "minio.internal:9000",
  "MINIO_ACCESS_KEY": "由平台分配",
  "MINIO_SECRET_KEY": "由平台分配",
  "MINIO_BUCKET": "由平台分配",
  "MINIO_PREFIX": "vln-recordings",
  "MINIO_REGION": "us-east-1",
  "MINIO_SECURE": false
}
```

这只是字段示例，不能直接作为有效配置使用；endpoint 填主机名和端口，不加 `http://`，是否 TLS 由 `MINIO_SECURE` 指定。不要将真实 JSON 提交到 Git，也不要将密钥值作为部署命令的参数。

```bash
chmod 600 /home/xr/.config/vln/minio.json

sudo bash scripts/deploy_robot_recorder.sh \
  --robot-id 431 --model ex001 --output /data/vln-recordings \
  --credentials /home/xr/.config/vln/minio.json \
  --receipt-public-key /home/xr/.config/vln/cpfs_receipt_ed25519.pub.pem
```

回传模式不要同时传 `--local-only`。如果已经部署过本地模式，应先在网页完成当前录制和结果填写，使用同一安装位置、录制路径和机器 ID，在上述命令中追加 `--restart` 切换模式；修改容器部署时保留原来的 `--container` 参数。

机器回传先上传至平台分配的兼容 S3 的接收端，等待接收端独立验证后签发回执。只有回执有效且清理条件允许时，回传 worker 才会清理对应本地原包；上传成功本身不代表已经进入质检平台。`cpfs_receipt` 等旧命名为兼容现有签名协议保留，不代表最终归档必须位于 CPFS。

当前线上原始数据最终归档在 `oss://zbl-open-data/VLN_RealData/` 下，普通录制按 `vln-recordings-ex001/raw/`、`vln-recordings-ex002/raw/` 分类，DAgger 按 `dagger-ex001/raw/`、`dagger-ex002/raw/` 分类，随后是机器人 ID、日期和录制 ID。开发机挂载根目录为 `/mnt/oss/zbl-open-data/VLN_RealData/`。转换结果仍存入 CPFS 的 `/mnt/cpfs/zbl-cpfs-new/SHARE/flash/vln-episodes/`。这些是平台端归档配置，不是机器人应直接写入的本地目录；机器安装参数 `--output` 始终填写机器人本地数据盘。

**新机器还需要平台侧登记接收前缀。** 当前仓库的 `transfer/cpfs_new_robot_worker.py` 明确只允许 `613`、`431`；部署新的机器人 ID 并不会自动修改接收器允许列表或质检来源配置。平台维护人员需为新 ID 配置接收、OSS 归档和质检发现，并确保同一前缀只有一个接收 worker。登记完成后以短样例确认“本地就绪 → 接收端上传 → OSS 已验证归档 → 质检可见”的完整链路。不要直接将旧 CPFS 接收脚本部署到线上替换现有 OSS 接收服务。

## 6. 启动、停止、日志和重复部署

安装会生成宿主机 `vln-recorder.service` 并启用开机启动。常用命令：

```bash
sudo vln-recorderctl status
sudo vln-recorderctl logs
sudo vln-recorderctl verify
sudo vln-recorderctl stop
sudo vln-recorderctl start
sudo vln-recorderctl restart
```

`verify` 触发与网页相同的话题校验并等待结果，最长轮询 45 秒，不会开始录制。`logs` 显示最近 100 行服务日志，`status` 同时查看 systemd 和网页接口状态。

通过控制命令停止或重启时，若还在录制、停止封包或等待任务结果，命令会拒绝操作。先在网页正常停止、填写结果并等待空闲，再重试。不要通过直接 kill 录制进程来绕过保护。

默认安装根目录为 `/opt/vln-recorder`，与录制目录分离。首次部署后重新执行同样的安装参数：若目标服务已经运行且配置相同，只做健康检查，不打断当前服务。更新代码或改变参数需要在空闲时明确追加 `--restart`：

```bash
git pull --ff-only
sudo bash scripts/deploy_robot_recorder.sh \
  --robot-id 431 --model ex001 --local-only \
  --output /data/vln-recordings --restart
```

重复部署时保留原机器 ID、模式、容器、输出目录及 ROS 参数，避免误用默认值生成另一套配置。录制目录用于持久化数据，更新代码不应删除或迁移现有录制。

## 7. 常见问题

- **端口被占用：** 先确认是否已有录制器。部署不会接管不属于自己的监听服务；确需使用其他端口时加 `--port 8082`，网页地址也相应变更。
- **网页可访问但话题校验失败：** 检查厂商驱动是否启动、模型是否匹配、ROS_DOMAIN_ID 和 RMW 是否与驱动一致。ROS2 位于容器时确认用了正确的 `--container`。
- **缺少 rclpy、rosbag2、MCAP 或厂商消息类型：** 按目标机器实际 ROS2 版本补齐，不要在系统 Python 里用 pip 替换 ROS2 依赖。安装器报错不表示应自动改驱动。
- **磁盘准入不通过：** 检查实际输出目录所在挂载点及剩余容量。默认策略保留 20 GB，低于 22 GB 停止录制，高于 25 GB 才允许恢复（此处 1 GB = 10⁹ 字节）；本地模式不会自动上传或腾出空间。通过归档、扩容等正常运维处理，勿直接删除未确认安全归档的原包。
- **回传一直等待 CPFS：** 检查机器前缀是否已登记、接收 worker 状态和公钥是否正确。等待回执期间不应手工伪造回执或删除原包。
- **服务启动失败：** 查看 `sudo vln-recorderctl logs` 和 `sudo journalctl -u vln-recorder.service -n 100 --no-pager`；记录依赖或路径错误即可，不要复制包含私有凭据的文件内容到公共日志。

全部参数以 `bash scripts/deploy_robot_recorder.sh --help` 的输出为准。
