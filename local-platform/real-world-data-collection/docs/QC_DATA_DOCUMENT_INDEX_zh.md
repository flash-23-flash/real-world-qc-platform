# 真机质检与数据分析总索引

本索引记录真机回放、质检、转换和统计面板的入口、数据口径及相关文件。

## 入口与输出

- 质检/回放：`http://qc.example.invalid:43194/`
- 数据分析：`http://qc.example.invalid:43194/qc_analytics.html`
- 统计接口：`GET /api/qc/analytics?start=YYYY-MM-DD&end=YYYY-MM-DD`
- 当前有效 Episode 索引：`/opt/vln-data/SHARE/flash/vln-episodes/ready.json`
- 成品目录：`/opt/vln-data/SHARE/flash/vln-episodes/PointNav/<原始录制日期>/`、`ObjectNav/<原始录制日期>/`

## 统计口径

- 记录数、数据量、录制小时：按录制记录统计；日期使用原始录制时间的北京时间日期。
- 已标注/未标注：记录是否有已提交的任务段。
- 质检通过/失败/待复核：记录级状态；质量正常/瑕疵/错误/待确认按任务段计数，因此两组数字可能不同。
- 转换成功/失败：以当前记录的最新转换任务和 `ready.json` 为准，历史失败尝试不重复计入当前失败。
- PointNav/ObjectNav 和物体类别：按已提交任务段计数；一条录制可同时包含两类任务。
- 失败原因：从当前质检报告中的明确错误/问题说明聚合，不把普通提示当成失败。

## 相关实现和说明

- `QC_QUICKSTART_zh.md`：平台操作、复核和转换条件。
- `MCAP_TO_EPISODE_zh.md`：MCAP→episode 质检包格式。
- `internnav_contract.py`、`internnav_validation.py`：训练导出字段与校验。
- `qc_workflow.py`：质检状态与分析指标。
- `qc_team_server.py`：质检及分析 HTTP 接口。
- `replay_static/qc_analytics.{html,js,css}`：统计面板。
- `mcap_to_internnav.py`：合格记录的 InternNav 转换；人工确认的像素目标才会写入 `goal.<camera>`。

## 像素目标标注

ObjectNav 可在回放图像上点击目标像素，保存相机、坐标和时间戳。转换器只接受相机/时间戳/图像范围均匹配的人工记录；匹配失败会保留缺失标记，不会复制或猜测坐标。当前未配置大模型服务，因此“AI 建议”仅作为待人工确认的来源字段，不会自动生成训练标签。
