# 真机视频网页回放：已恢复

本次已实际启动并测试：机器人录制 → MinIO → CPFS → 只读回放服务 → SSH 隧道 → 本机浏览器。

## 现在怎么查看

在当前 Windows 电脑浏览器打开：

**http://127.0.0.1:8093/**

选择 `run_20260921T060604Z_8e061117`，点击视频播放。默认 1× 对应约 20.47 秒的校正视频；可拖动进度条、切换倍速、搜索记录、下载原版或网页版本。

前端必须通过这个 HTTP 地址访问，不能直接双击 `replay_static/index.html`，因为记录列表依赖 `/api/runs`。

## 完整链路

![链路框图](pipeline_flow.png)

机器人中保留 MCAP 与逐帧时间戳；此次最小上传包仅有头部 RGB MP4、episode、manifest 与完成标记。MinIO 到 CPFS 使用已知 session key 的单次 GET 同步，核验文件大小和 SHA-256 后发布 `CPFS_READY`。

网页适配副本在 CPFS 上生成，不覆盖原视频、原 manifest 或 MinIO 对象。当前不是实时直播，也未开启新录制的自动持续同步。

## 日后重新启动

目前服务和隧道均已启动，不必重复执行以下命令。重复启动会提示 8093 端口已被占用；不要因此终止不明进程。

### A. 开发机上的回放服务

只在远端服务已停止时，于 `new-dev-01` 的 SSH 终端运行：

```bash
cd /opt/vln-data/USERS/flash/vln-replay
bash start_replay_server.sh
```

默认读取 `/opt/vln-data/USERS/flash/vln-recordings`，仅监听 `127.0.0.1:8093`。前台启动后保持终端打开；Ctrl+C 停止自己启动的服务。

本次后台进程 PID 存在 `vln-replay/replay.pid`，日志为 `vln-replay/replay.log`。PID 会随重启变化，不能凭旧 PID 终止进程。

### B. Windows 本机的 SSH 隧道

电脑重启、网络断开或本地隧道关闭后，在 **Windows 本地 PowerShell**（不是开发机 Bash）运行：

```powershell
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -L 127.0.0.1:8093:127.0.0.1:8093 new-dev-01
```

保持窗口打开，再访问 http://127.0.0.1:8093/ 。也可使用本目录 `open_replay_tunnel.ps1`。

如果本地 8093 已被其它程序使用，改成本地 8094，远端端口仍为 8093：

```powershell
ssh -N -T -o ExitOnForwardFailure=yes -L 127.0.0.1:8094:127.0.0.1:8093 new-dev-01
```

然后访问 http://127.0.0.1:8094/ 。无需在开发机公网开放 HTTP 端口，也无需重新连接机器人。

### C. 文件位置

```text
开发机回放代码：
/opt/vln-data/USERS/flash/vln-replay/

本次录制目录：
/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-21/run_20260921T060604Z_8e061117/

原始导出：derived/head_rgb.mp4
网页副本：derived/head_rgb_web.mp4
时序说明：derived/playback.json
```

## 为什么原视频像慢放

从机器人现存 `derived/frames.jsonl` 只读核验：

| 项目 | 实测值 |
| --- | --- |
| 成功解码的图像帧数 | 608 |
| 首末图像采集时间戳跨度 | 20.432358144 秒 |
| 平均采集帧率 `(608-1)/跨度` | 29.7077799695 fps |
| 旧导出脚本帧率 | 固定 15 fps |
| 旧视频时长 `608/15` | 40.5333 秒 |
| 新网页副本时长 `608/29.7078` | 20.4660 秒 |
| 时长拉伸因子 | 1.98052 倍，约半速 |

根因在旧 `derive_session.py`：将所有采集帧逐帧写入视频，却把 `VideoWriter` 帧率固定为 15，忽略真实时间戳。MinIO 和 CPFS 传输前后哈希一致，不是上传把视频变慢。

网页副本按平均采集帧率调整时间轴，转为 H.264 / yuv420p / faststart，并保留608帧。使用的是平均恒定帧率近似，不是逐帧可变帧率重建。20.466秒比首末时间戳跨度多约一个帧间隔，因为容器还包含最后一帧的显示时长。

实现参见 `prepare_browser_video.py`。FFmpeg 时间戳滤镜见 [setpts 官方文档](https://ffmpeg.org/ffmpeg-filters.html#setpts_002c-asetpts)，MP4 前置索引见 [mov/mp4 官方文档](https://ffmpeg.org/ffmpeg-formats.html#mov_002c-mp4_002c-ismv)。

后续导出源码已改为从每路有效图像时间戳推导帧率，异常时尝试 bag 时间并记录 QC。更新后的 `derive_session.py` 必须与 `video_timing.py` 一起部署；本轮已更新本地和开发机代码，**未覆盖机器人当前部署脚本，也未重新处理其原始录制**。

## 实际验证

- 65 项离线测试通过：同步校验、HTTP Range/HEAD、路径安全、时间戳推导等。
- Windows 本机 Edge 实际通过 SSH 隧道播放：1280×720、20.466019秒，未出现解码错误。
- 验证播放、跳转、倍速、搜索、刷新、手机布局、接口失败后的重试。
- 视频请求返回 HTTP 206；页面没有 JavaScript 异常。
- 原视频仍为 29,973,184 bytes，SHA-256 为 `2672005f509c04fad9146898a4367b8c1f6c6e4c6d042bff1e1b28fea6eba6e0`。
- 网页副本为 10,361,358 bytes，SHA-256 为 `886cc1546c09c00feb6435c938dacea5ced25025b7b6213bc9dd719d98ee267e`。

网页截图：`replay_browser_verified.png`；移动布局截图：`replay_mobile_verified.png`。
流程图已按流程图技能的步骤和边界整理为本地 SVG/PNG，并嵌入网页；FigJam 外部版本需用户在工具卡片选择工作区，本轮未生成外部 FigJam 文件。
