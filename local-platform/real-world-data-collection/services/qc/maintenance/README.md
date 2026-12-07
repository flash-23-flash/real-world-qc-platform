# 回放索引预热与只读回放

## 预建索引

质检 API 可以按需建立回放索引。安装器默认启用 `vln-qc@indexer` 预建索引。需要手动处理时，在仓库根目录运行以下命令，使用与质检 API 相同的录制根目录和缓存目录。下文假设已载入服务环境文件，并显式设置了 `VLN_TIMELINE_CACHE`。该变量在默认部署中对应 `$VLN_QC_STATE_DIR/cache`。

```bash
.venv-qc/bin/python services/qc/maintenance/warm_indexes.py \
    --root "$VLN_RECORDINGS_ROOT" --cache "$VLN_TIMELINE_CACHE" --workers 2
```

默认扫描一次。加 `--since YYYY-MM-DD` 可按北京时间的录制日期筛选，加 `--watch` 可在 Linux 上每 60 秒重新检查一次。多来源部署沿用服务的 `VLN_RECORDING_SOURCES_CONFIG` 和 `VLN_VERIFIED_RELOCATIONS`。程序只处理已结束且缺少索引的录制，写入对应缓存目录。每条索引复用 API 的构建锁和完整性校验。收到终止信号时会等待当前一批录制处理完毕。

## 独立的只读回放入口

需要独立回放页面时，可在与质检服务相同的 Python 环境运行以下命令。该入口使用本机回环地址，独立端口默认取 8095。

```bash
export PYTHONPATH="$PWD/services/qc/backend:$PWD/services/qc/converter:$PWD/services/qc/publication${PYTHONPATH:+:$PYTHONPATH}"
.venv-qc/bin/python services/qc/backend/timeline_server.py --entry data.html \
    --root "$VLN_RECORDINGS_ROOT" --cache "$VLN_TIMELINE_CACHE" \
    --static "$PWD/services/qc/web/replay" --port "${VLN_READ_ONLY_REPLAY_PORT:-8095}"
```

在浏览器打开 `http://127.0.0.1:8095/data.html`。该入口可浏览录制和生成回放缓存。人工质检提交使用质检服务的工作台入口。

长期运行时，可参照 [systemd 示例](vln-qc-readonly-replay.service.example) 配置自动重启。示例假设仓库在 `/opt/real-world-data-collection`，虚拟环境在仓库的 `.venv-qc`。将单元中的路径、运行用户、配置文件和端口替换成部署值后，由该主机的 systemd 管理进程恢复。旧部署的 `replay_guard.py` 用进程参数轮询恢复这一个回放进程，新部署由单元直接跟踪前台服务。
