# 最小画面链路：MinIO → CPFS 实测完成

核验时间：2026-09-21 15:22:52（北京时间）。本次为单条录制的一次性同步，未启动自动同步后台服务。

## 数据位置

MinIO 来源（只读 GET，未扫描整个桶、未删除或改写对象）：

```text
s3://vln-test/vln-recordings/raw/ex001_robot7/2026-09-21/run_20260921T060604Z_8e061117/
```

CPFS 最终目录（在 SSH 别名 `new-dev-01` 所指向的节点核验）：

```text
/opt/vln-data/USERS/flash/vln-recordings/raw/ex001_robot7/2026-09-21/run_20260921T060604Z_8e061117/
  episode.json            613 bytes
  derived/head_rgb.mp4     29973184 bytes
  manifest.json           640 bytes
  _SUCCESS                193 bytes
  CPFS_READY              300 bytes
```

使用 `USERS/flash` 是因为当前用户有该目录写权限；不是旧示例中的 `open_data/vln-recordings`。
本次仅包含画面回放所需 MP4 与元数据，不代表 MCAP、深度、位姿或控制数据已经同步。

## 核验结果

- 从远端 `_SUCCESS` 校验 manifest 原始字节的 SHA-256 和文件数（2 个有效载荷文件）。
- 视频与 episode 元数据下载时以及最终落盘后均核对大小与 SHA-256，全部通过。
- 回放服务的 `Catalog` 能发现该 episode；未额外启动远端网页服务，未声称完成浏览器解码测试。
- CPFS 节点未安装 ffprobe，因此此次未做 ffprobe 解码/媒体参数检查。
- 重复运行返回 `ALREADY_READY verified`，不会重新下载或覆盖已完成录制。
- `test_sync_cpfs_session.py` 的 19 项离线测试通过，包括错误哈希、危险路径、已有目录保护、CPFS 发布兼容和中断不可见性。

```text
episode.json SHA256:
ddab1c7d093c39bc519acb58a1b4877f7ed6b6ff485f0cae43d160e43485c75a

derived/head_rgb.mp4 SHA256:
2672005f509c04fad9146898a4367b8c1f6c6e4c6d042bff1e1b28fea6eba6e0

manifest.json SHA256:
2ae6599b27b30b9a7d2b786c55c690237dd7131718dec3bd24c557b81c1803f5
```

## 同步实现及复用

新增 `sync_cpfs_session.py`：直接 GET 已知 session 的完成标记、manifest 和 manifest 内文件，不需要 ListBucket/DeleteObject 权限。凭据仅从环境变量或标准输入读取，不保存在脚本中。

CPFS 节点本次运行位置为 `/tmp/sync_cpfs_session.py`，Python 环境为 `/tmp/vln-sync-venv`；二者是临时部署，长期使用应另行部署。本地目录保留了脚本及测试源码。

在 CPFS 节点设置有效的 `MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY` 后，可重复核验：

```bash
/tmp/vln-sync-venv/bin/python /tmp/sync_cpfs_session.py \
  --endpoint PRIVATE_NETWORK_HOST:9000 \
  --bucket vln-test \
  --region us-east-1 \
  --session-key vln-recordings/raw/ex001_robot7/2026-09-21/run_20260921T060604Z_8e061117 \
  --dest /opt/vln-data/USERS/flash/vln-recordings
```

CPFS FUSE 不支持 `renameat2(RENAME_NOREPLACE)`，同步器已增加兼容发布：独占创建最终目录，搬运核验后的文件，最后发布完成标记。存在同名目录时不会覆盖；失败目录保留待检查。

首次失败留下的核验暂存副本保留在以下位置，不在回放根目录内，不会被回放程序列出；未删除任何既有数据：

```text
/opt/vln-data/USERS/flash/.vln-recordings-syncing/run_20260921T060604Z_8e061117-tcg63vcu/
```

后续启动回放服务时，需显式将 `--root` 指向 `/opt/vln-data/USERS/flash/vln-recordings`，而非旧默认 `open_data` 路径。
