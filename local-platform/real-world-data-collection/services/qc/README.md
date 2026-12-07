# 真机数据质检服务

本目录收录 2026-12-03 从运行环境核对的质检工作台、质检 API、转换 worker、Episode 发布、回放索引和数据统计看板。入口是 [run.py](run.py)，部署脚本位于 [scripts/deploy_qc_platform.sh](../../scripts/deploy_qc_platform.sh)。同事可以在同一个 checkout 中修改前后端并在本机验证。

## 在 Linux 上启动

使用 Linux、Python 3.10、venv 和可用的 systemd 用户会话。安装脚本将 Python 依赖安装到仓库的 `.venv-qc/`。质检主机只需读取已落盘的录制。状态目录需要支持 SQLite 锁、文件锁和原子重命名。

以下命令创建一个独立的空平台，适合首次验收。从仓库根目录执行。

```bash
mkdir -p "$HOME/.config/vln-qc" "$HOME/vln-qc/recordings" "$HOME/vln-qc/state"
cat > "$HOME/.config/vln-qc/qc.env" <<EOF
VLN_RECORDINGS_ROOT=$HOME/vln-qc/recordings
VLN_QC_STATE_DIR=$HOME/vln-qc/state
VLN_QC_EXPORT_DATE=$(date +%Y%m%d)
EOF
bash scripts/deploy_qc_platform.sh "$HOME/.config/vln-qc/qc.env"
systemctl --user is-active vln-qc@{api,worker,indexer,web,analytics}
```

在服务主机打开 [质检工作台](http://127.0.0.1:43194/) 或 [统计看板](http://127.0.0.1:43195/)。从开发机使用 SSH 时，可同时转发两个地址。

```bash
ssh -L 43194:127.0.0.1:43194 -L 43195:127.0.0.1:43195 <质检服务主机>
```

完整配置见 [.env.example](.env.example)。安装器读取的环境文件使用展开后的绝对路径。需要退出登录后持续运行时，由主机管理员为服务账号启用 systemd user lingering。

## 接入录制和转换目标

- **录制**　将 `VLN_RECORDINGS_ROOT` 指向已有录制根目录，目录结构为 `<机器人>/<日期>/<录制>/episode.json`，同一录制的包位于 `raw/bag/`。索引和人工质检结果写入独立状态目录。首次部署可以用一份测试录制完成端到端验收。
- **多来源**　将 `VLN_RECORDING_SOURCES_CONFIG` 指向服务主机的私有 JSON 文件。示例见下方。`legacy_root` 与主录制根目录相同，每个 `mounts[].path` 指向该来源的 `raw/<机器人>`，每个缓存目录可写。
- **质检状态**　API、worker 与 indexer 使用同一套录制、索引和状态配置。目录中包括质检文档、转换队列、任务版本、回放缓存和转换产物。要接替现有实例，请先备份运行配置和状态，并在切换时使用原服务对应的目录。开发环境使用自己的状态和输出目录，避免消费正式队列。
- **转换产物**　默认写入 `VLN_QC_STATE_DIR/episodes`。指定 `VLN_EPISODES_ROOT` 后该目录须已挂载并可写。启用 OSS 发布的实例配置 `VLN_QC_OSS_PUBLICATION=1`、`VLN_QC_OSS_ROOT`、`VLN_QC_OSS_PREFIX` 和受限凭据文件。文件中的键为 `endpoint`、`bucket`、`access_key_id`、`access_key_secret`，临时凭据另填 `security_token`。挂载路径和对象前缀必须指向同一位置。
- **OSS 分类**　普通 EX001 / EX002 分别进入 `vln-episodes-ex001` / `vln-episodes-ex002`，DAgger 对应 `dagger-vln-episodes-ex001` / `dagger-vln-episodes-ex002`。各类别按任务、录制年月和录制日期分层。需要持续发布清单时启用 `systemctl --user enable --now vln-qc@catalog`。PointNav 标注补算角色为 `vln-qc@pointnav`，按部署需要单独启用。

```json
{
  "schema": "vln-recording-sources/1",
  "legacy_root": "/srv/vln/recordings",
  "mounts": [
    {
      "robot": "ex002_demo",
      "path": "/mnt/example/raw/ex002_demo",
      "cache_root": "/var/lib/vln-qc/source-cache/ex002_demo"
    }
  ]
}
```

`VLN_QC_EXPORT_DATE` 是队列的固定批次标签，格式为 YYYYMMDD。首次创建新队列时设置一次。接替已有队列时沿用原 API 和 worker 的批次值及原始数据、输出和状态目录，保证已排队任务的身份一致。OSS 发布和本地 PointNav 补算都需要填写此项。OSS 模式下请一并启动 `vln-qc@catalog`，由它维护就绪清单。

团队共享时，将工作台和统计网关接入现有的受控反向代理。按部署配置 `VLN_QC_ALLOW_HOSTS`、`VLN_QC_ALLOW_NETS`、`VLN_QC_WEB_URL` 和 `VLN_QC_ANALYTICS_URL`，保留浏览器的 Host 和 Origin。工作台经同一个来源获取令牌并提交质检，后端 API 监听回环地址。

## 修改、验证与升级

| 修改内容 | 代码入口 |
| --- | --- |
| 质检表单、共享标签、默认相机、回放界面 | `web/`、`backend/shared_tags.py` |
| API、自动检查、轨迹、队列 | `backend/qc_team_server.py`、`backend/qc_scan.py`、`backend/trajectory_*.py`、`backend/qc_workflow.py` |
| 转换、输出分类和发布 | `backend/qc_conversion_worker.py`、`converter/`、`publication/` |
| 访问控制、统计看板 | `gateway/`、`analytics/`、`web/qc_analytics.*` |
| 回放预热、独立只读回放 | [maintenance/README.md](maintenance/README.md) |
| 跨主机分担回放计算 | [可选回放副本的来源与运行方法](gateway/replica/README.md) |

在开发分支修改并运行冒烟测试，然后向 `main` 提交合并请求。

```bash
python3 -m venv .venv-qc
.venv-qc/bin/python -m pip install -r services/qc/requirements.txt
.venv-qc/bin/python -m unittest discover -s services/qc/tests -v
```

无需 systemd 的开发环境可以分终端运行各角色。下面的例子从环境文件载入配置，传入的角色可取 `api`、`web`、`analytics`、`worker` 或 `indexer`。

```bash
set -a
. "$HOME/.config/vln-qc/qc.env"
set +a
.venv-qc/bin/python services/qc/run.py api
```

受管服务日志见 `journalctl --user -u vln-qc@worker -f`，其他角色替换末尾名称。维护窗口升级时，先让正在转换的任务完成，记录当前 Git 提交并备份质检状态，停止本机启用的各角色，再拉取已合并的代码。重新运行安装脚本会重启五个默认角色。额外启用的发布或标注角色需分别启动。回退使用上一个已验证的提交及与其兼容的状态备份。
