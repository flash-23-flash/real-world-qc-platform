# 可选的只读回放副本

单机质检使用权威后端的回放与轨迹计算。独立副本可将回放计算移到另一台机器，质检写入仍由主网关提交给权威服务。

## 代码来源

`node2_backend.py` 来自 2026-10-29 有成功部署回执的副本版本。`trajectory_jobs.py`、`remote_replay.py`、`compact_poses.py` 来自同日读取的线上源文件，配套的 `replay_requests.py`、`replay_io.py` 和 `timeline_index.py` 来自 2026-10-22 的副本部署包。副本使用自己的索引读取器与请求调度接口，并复用本仓库的质检算法。

宿主机路径、监听端口和隧道端口由部署配置指定。2026-12-03 检查时，权威机上的旧副本转发端口已断开，版本依据为上述部署存档。恢复出的服务使用独立合成 MCAP 验证了鉴权、索引、分块读取、快照及 JPEG 回放。

## 权威机上的文件读取服务

使用质检服务的 Python 环境。在权限受控的目录放置 `config.json` 和 `token`。令牌使用部署时生成的随机值，两端配置相同，文件仅允许服务账号读取。示例配置中的路径按实际部署填写。

```json
{
  "root": "/srv/qc/recordings",
  "cache": "/srv/qc/index",
  "qc": "/srv/qc/state",
  "annotations": "/srv/qc/annotations",
  "sources": "/etc/vln-qc/sources.json",
  "replica_root": "/srv/qc-replica"
}
```

`root`、`cache`、`qc`、`annotations` 和 `sources` 分别对应权威服务的录制根目录、索引缓存、质检数据库、标注数据库与采集源配置。`replica_root` 为副本端镜像根目录。文件读取服务从已有的 `qc.sqlite3`、`workflow.sqlite3`、`scan_jobs.sqlite3` 和 `annotations.sqlite3` 生成一致性快照，并在配置目录内保存清单及快照。目录仅供授权运维和服务账号使用。

在 `services/qc` 下运行

```sh
VLN_QC_REPLICA_EXPORT_DIR=/etc/vln-qc/export python gateway/source_export.py
```

环回监听默认端口为 18197，可用 `VLN_QC_REPLICA_EXPORT_PORT` 更改。两机部署应将此端口和权威后端通过现有的 SSH 或受控隧道转发到副本机器的环回地址。

## 副本机

安装相同的 Python 依赖，在 `services/qc` 下运行

```sh
export VLN_QC_REPLICA_CACHE_DIR=/srv/qc-replica
export VLN_QC_REPLICA_TOKEN_FILE=/etc/vln-qc/replica-token
export VLN_QC_REPLICA_API_PORT=8097
export VLN_QC_REPLICA_API_HOST_PORT=8097
export VLN_QC_REPLICA_EXPORT_PORT=18197
python gateway/replica/node2_backend.py
```

`VLN_QC_REPLICA_API_PORT` 是副本机本地访问权威服务的端口。如使用隧道，`VLN_QC_REPLICA_API_HOST_PORT` 填权威后端实际的监听端口。副本程序监听本机环回的 8098，可用 `VLN_QC_REPLICA_LISTEN_PORT` 更改。

将副本监听端口转发到质检网关机器的环回地址，设置网关的 `VLN_QC_REPLAY_PORT` 为转发端口并重启网关。整条轨迹自动检查继续由权威机处理，以复用持久化位姿索引和预热结果。
