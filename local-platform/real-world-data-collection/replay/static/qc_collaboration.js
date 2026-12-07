'use strict';
/* Shared metadata only: this board never writes assignments, QC decisions or raw data. */
(() => {
  const node = (tag, cls, text) => { const value = document.createElement(tag); if (cls) value.className = cls; if (text != null) value.textContent = String(text); return value; };
  const byId = id => document.getElementById(id);
  const storageKey = 'vln.qc.declared-reviewer.v1';
  const dateStorageKey = 'vln.qc.recording-date-filter.v1';
  let operatorId = '', data = {members: [], assignments: []}, fetching = false;
  const expandedRecords = new Set();
  try { operatorId = localStorage.getItem(storageKey) || ''; } catch (_) {}
  const root = node('section', 'panel qc-team-board'); root.id = 'qc-team-board';
  root.setAttribute('aria-labelledby', 'qc-team-title');
  root.innerHTML = `
    <div class="panel-head"><h2 id="qc-team-title">质检任务 <span id="qc-team-total" class="counter">0</span></h2><button id="qc-team-refresh" class="quiet" title="刷新共享任务与质检结果">↻ 刷新</button></div>
    <div class="qc-team-controls">
      <label class="qc-team-identity">我是<select id="qc-team-operator"><option value="">请选择本人</option></select></label>
      <label>任务范围<select id="qc-team-scope"><option value="all">全部任务</option><option value="mine">我的任务</option></select></label>
      <label>状态<select id="qc-team-status"><option value="all">全部状态</option><option value="pending">待标注</option><option value="reviewing">待人工确认</option><option value="scanning">检查中</option><option value="failed">未通过</option><option value="approved">质检完成</option><option value="queued">等待转换</option><option value="running">转换中</option><option value="ready">已转换</option><option value="conversion_failed">转换失败</option></select></label>
      <label class="qc-team-search"><span class="sr-only">搜索任务</span><input id="qc-team-query" type="search" placeholder="搜索指令 / 机器人 / ID"></label>
      <label>录制开始日期<input id="qc-team-date-from" type="date" aria-label="录制开始日期"></label>
      <label>录制结束日期<input id="qc-team-date-to" type="date" aria-label="录制结束日期"></label>
      <div class="qc-team-date-note"><span>按原始录制日期（北京时间）筛选</span><button id="qc-team-date-clear" class="quiet" type="button">清空日期</button></div>
    </div>
    <p class="qc-team-identity-note">姓名仅用于分工与署名，不是身份认证；请选择本人。</p>
    <div id="qc-team-message" class="qc-team-message" role="status">正在读取共享任务分配…</div>
    <div class="qc-team-table-wrap" tabindex="0" aria-label="共享质检任务列表"><table class="qc-team-table"><thead class="sr-only"><tr><th>录制 / 机器人</th><th>负责人</th><th>时长</th><th>质检结果</th><th>EPISODE 转换 / 输出位置</th><th>操作</th></tr></thead><tbody id="qc-team-rows"></tbody></table></div>
    <details class="qc-team-summary"><summary id="qc-team-summary-label">团队进度</summary><div id="qc-team-members" class="qc-team-members"></div></details>
    <details class="qc-team-help"><summary>自动转换说明</summary><p class="qc-team-footnote">人工审核合格后自动转换，所有人可见结果，每 10 秒同步。原始 MCAP 只读。转换不代表训练就绪，缺失的目标或专家标签仍需补齐。</p></details>`;
  const shell = document.querySelector('.shell'); if (!shell) return;
  const sidebar = document.querySelector('.sidebar');
  if (sidebar) sidebar.prepend(root); else shell.insertAdjacentElement('beforebegin', root);
  byId('qc-team-scope').value = operatorId ? 'mine' : 'all';
  try {
    const dates = JSON.parse(localStorage.getItem(dateStorageKey) || '{}');
    if (typeof dates.from === 'string') byId('qc-team-date-from').value = dates.from;
    if (typeof dates.to === 'string') byId('qc-team-date-to').value = dates.to;
  } catch (_) {}
  const operator = () => data.members.find(member => member.id === operatorId) || null;
  const memberName = value => data.members.find(member => member.id === value)?.name || value || '未分配';
  const duration = seconds => { const n = Number(seconds); if (!Number.isFinite(n) || n < 0) return '—'; return n >= 3600 ? `${(n / 3600).toFixed(1)} 小时` : `${Math.floor(n / 60)} 分 ${Math.round(n % 60)} 秒`; };
  const conversion = row => typeof row.conversion === 'object' && row.conversion ? row.conversion : {status: row.conversion_status, output: row.output_path || row.output, error: row.conversion_error};
  const conversionState = row => String(conversion(row).status || 'not_eligible');
  function qcState(row) {
    const report = row.report_status || row.report?.overall_status || row.qc_status || '';
    const doc = row.document_status || row.doc_status || row.document?.status || '';
    // QC completion is independent from the Episode worker outcome. A failed
    // conversion must not turn an authoritative completed review into pending.
    if (row.qc_completed === true) return 'approved';
    const legacy = typeof row.qc_completed !== 'boolean';
    if (legacy && (row.qualified === true || row.eligible === true || row.qc_status === 'approved')) return 'approved';
    if (['fail', 'error', 'failed'].includes(report) || doc === 'rejected' || row.qc_status === 'failed' || ['failed', 'error'].includes(row.scan_status || row.scan?.status)) return 'failed';
    if (report === 'running' || ['queued', 'running'].includes(row.scan_status || row.scan?.status)) return 'scanning';
    if (legacy && doc === 'approved' && report === 'pass' && row.eligible !== false && row.qualified !== false && !['blocked', 'stale', 'superseded'].includes(conversionState(row))) return 'approved';
    if (row.segment_count === 0 || row.annotation_segment_count === 0 || row.document?.segments?.length === 0) return 'pending';
    if ((doc && doc !== 'draft') || (report && report !== 'not_scanned') || Number(row.document_version || row.doc_version) > 0) return 'reviewing';
    return 'pending';
  }
  const qcLabels = {pending: '待标注', reviewing: '待人工确认', scanning: '检查中', failed: '未通过', approved: '质检完成'};
  const conversionLabels = {not_eligible: '待质检合格', pending: '等待转换', queued: '等待转换', running: '转换中', converting: '转换中', ready: '已转换', succeeded: '已转换', completed: '已转换', failed: '转换失败', error: '转换失败', stale: '结果已过期，待重审', superseded: '新版本待转换', blocked: '待满足转换条件'};
  const conversionPhase = row => { const state = conversionState(row); return ['succeeded', 'completed'].includes(state) ? 'ready' : state === 'pending' ? 'queued' : state === 'converting' ? 'running' : state === 'error' ? 'failed' : state === 'blocked' ? 'not_eligible' : state; };
  function stateMatches(row, filter) { return filter === 'all' || (['queued', 'running', 'ready'].includes(filter) ? conversionPhase(row) === filter : filter === 'conversion_failed' ? ['failed', 'error'].includes(conversionState(row)) : qcState(row) === filter); }
  function renderMembers() {
    const wrap = byId('qc-team-members'); wrap.replaceChildren();
    for (const member of data.members) {
      const rows = data.assignments.filter(row => row.assignee === member.id);
      const approved = rows.filter(row => qcState(row) === 'approved').length;
      const card = node('button', `qc-member-card${member.id === operatorId ? ' selected' : ''}`);
      card.type = 'button'; card.title = `查看 ${member.name} 的任务（不改变当前质检员身份）`;
      card.append(node('strong', '', member.name), node('span', 'qc-member-count', `${rows.length} 条 · 合格 ${approved}`), node('small', '', duration(rows.reduce((sum, row) => sum + (Number(row.duration_s ?? row.duration) || 0), 0))));
      card.onclick = () => { byId('qc-team-scope').value = `member:${member.id}`; renderRows(); };
      wrap.append(card);
    }
    byId('qc-team-total').textContent = data.assignments.length;
    byId('qc-team-summary-label').textContent = `团队进度 · ${data.assignments.filter(row => qcState(row) === 'approved').length} / ${data.assignments.length} 合格`;
  }
  function renderPicker() {
    const picker = byId('qc-team-operator');
    picker.replaceChildren(node('option', '', '请选择本人')); picker.firstChild.value = '';
    const scope = byId('qc-team-scope'), previousScope = scope.value;
    scope.replaceChildren(); for (const [value, text] of [['all', '全部任务'], ['mine', '我的任务']]) { const option = node('option', '', text); option.value = value; scope.append(option); }
    for (const member of data.members) {
      const option = node('option', '', member.name); option.value = member.id; picker.append(option);
      const filter = node('option', '', `${member.name} 的任务`); filter.value = `member:${member.id}`; scope.append(filter);
    }
    picker.value = operatorId; scope.value = Array.from(scope.options).some(item => item.value === previousScope) ? previousScope : 'all';
  }
  function openSession(event, sessionId) {
    // Reuse the existing player so QC/annotation dirty guards run before switching.
    const buttons = Array.from(document.querySelectorAll('#sessions button[data-session-id]'));
    const button = buttons.find(item => item.dataset.sessionId === sessionId);
    if (button) { event.preventDefault(); button.click(); document.querySelector('.session-overview')?.scrollIntoView({behavior: 'smooth', block: 'start'}); }
  }
  function renderRows() {
    const scroll = root.querySelector('.qc-team-table-wrap'), scrollTop = scroll.scrollTop;
    const scope = byId('qc-team-scope').value, query = byId('qc-team-query').value.trim().toLowerCase(), filter = byId('qc-team-status').value;
    const mine = scope === 'mine', assignee = mine ? operatorId : scope.startsWith('member:') ? scope.slice(7) : null;
    const from = byId('qc-team-date-from').value, to = byId('qc-team-date-to').value;
    const invalidRange = Boolean(from && to && from > to), dateActive = Boolean(from || to);
    byId('qc-team-date-to').setCustomValidity(invalidRange ? '结束日期不能早于开始日期' : '');
    const scoped = data.assignments.filter(row => (!mine || operatorId) && (!assignee || row.assignee === assignee) && stateMatches(row, filter) && `${row.session_id} ${row.title || ''} ${row.original_title || ''} ${row.instruction || ''} ${row.robot_id || ''}`.toLowerCase().includes(query));
    // Dates are normalized by the API in Asia/Shanghai. Never use the uniform
    // batch title, browser timezone, assignment time, or last edit timestamp.
    const hasDate = row => typeof row.recorded_date === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(row.recorded_date);
    const rows = invalidRange ? [] : scoped.filter(row => !dateActive || (hasDate(row) && (!from || row.recorded_date >= from) && (!to || row.recorded_date <= to)));
    const tbody = byId('qc-team-rows'); tbody.replaceChildren();
    if (!rows.length) { const row = node('tr'), td = node('td', 'empty', mine && !operatorId ? '请先选择本人姓名，再查看我的任务。' : '当前筛选没有任务。'); td.colSpan = 6; row.append(td); tbody.append(row); }
    const selectedId = new URL(location.href).searchParams.get('session');
    for (const item of rows) {
      const row = node('tr', item.session_id === selectedId ? 'is-current' : ''); row.dataset.sessionId = item.session_id;
      const title = node('td', 'qc-team-record');
      const heading = node('strong', '', item.title || item.instruction || item.session_id); heading.title = heading.textContent;
      title.append(heading, node('small', '', `${item.robot_id || '机器人未标识'} · ${duration(item.duration_s ?? item.duration)}${scope === 'all' ? ` · ${memberName(item.assignee)}` : ''}`));
      title.append(node('small', 'qc-team-recorded-date', hasDate(item) ? `录制：${item.recorded_date}${item.recorded_date_source === 'session_id' ? '（来自记录 ID）' : ''}` : '录制日期未知'));
      const qc = qcState(item), qcCell = node('td', 'qc-team-qc'); qcCell.append(node('span', `qc-team-badge ${qc}`, qcLabels[qc]));
      const autoFailed = ['fail', 'error', 'failed'].includes(item.report_status || item.report?.overall_status || item.qc_status) || ['failed', 'error'].includes(item.scan_status || item.scan?.status);
      if (autoFailed) qcCell.append(node('span', 'qc-team-badge failed qc-auto-check-failure', '自动检查异常 / 有失败项'));
      const output = node('td', 'qc-team-output'), task = conversion(item), phase = conversionPhase(item);
      const rawState = conversionState(item);
      const blockedIssue = rawState === 'blocked' && task.reason && task.reason !== 'waiting for approved full QC';
      if (blockedIssue || !['not_eligible', 'blocked'].includes(rawState)) output.append(node('span', `qc-team-badge ${blockedIssue ? 'blocked' : phase}`, conversionLabels[rawState] || rawState));
      const path = typeof task.output === 'string' ? task.output : task.output?.path || task.output?.output_path || task.output_path || task.output_dir;
      // Task-classified dataset folders are the usable exports. The top-level
      // path may now be an internal job/audit directory, so only show it for
      // legacy outputs that do not provide dataset locations.
      const datasets = Array.isArray(task.output?.datasets) ? task.output.datasets.filter(dataset => typeof dataset?.path === 'string' && dataset.path.trim()) : [];
      const details = node('details', 'qc-team-record-details'), detailBody = node('div', 'qc-team-record-detail-body');
      const hasError = autoFailed || Boolean(task.error) || blockedIssue || ['failed', 'error', 'stale', 'superseded'].includes(rawState);
      details.append(node('summary', hasError ? 'qc-team-error' : '', hasError ? '查看异常详情' : datasets.length || path ? '输出与详情' : '详情'));
      detailBody.append(node('small', 'mono', item.session_id), node('small', '', `负责人：${memberName(item.assignee)}${item.document_version != null ? ` · 标注 v${item.document_version}` : ''}`));
      if (autoFailed) detailBody.append(node('small', 'qc-team-error', '自动检查存在失败或异常，请打开记录查看检查明细；不会自动覆盖人工审核结论。'));
      if (datasets.length) {
        for (const dataset of datasets) {
          if (dataset.task_type) detailBody.append(node('small', '', `${dataset.task_type} 数据集`));
          detailBody.append(node('code', '', dataset.path));
        }
      } else if (path) detailBody.append(node('code', '', path));
      if (task.error) detailBody.append(node('small', 'qc-team-error', typeof task.error === 'string' ? task.error : JSON.stringify(task.error)));
      if (task.reason && task.reason !== task.error) detailBody.append(node('small', '', task.reason));
      if (Array.isArray(item.blockers) && item.blockers.length) detailBody.append(node('small', '', item.blockers.join('；')));
      details.append(detailBody); details.open = expandedRecords.has(item.session_id);
      details.ontoggle = () => { if (details.open) expandedRecords.add(item.session_id); else expandedRecords.delete(item.session_id); };
      output.append(details);
      const action = node('td', 'qc-team-action'), link = node('a', 'qc-team-open', '打开');
      const url = new URL(location.href); url.searchParams.set('session', item.session_id); link.href = `${url.pathname}${url.search}${url.hash}`;
      link.addEventListener('click', event => openSession(event, item.session_id)); action.append(link);
      row.append(title, node('td', 'sr-only', memberName(item.assignee)), node('td', 'sr-only', duration(item.duration_s ?? item.duration)), qcCell, output, action); tbody.append(row);
    }
    scroll.scrollTop = scrollTop;
    const message = byId('qc-team-message'); message.dataset.state = invalidRange ? 'error' : 'ready';
    const unknown = dateActive ? scoped.filter(row => !hasDate(row)).length : 0;
    message.textContent = invalidRange ? '结束日期不能早于开始日期，请调整日期或清空。' : `显示 ${rows.length} / ${data.assignments.length} 条 · 已同步 ${new Date().toLocaleTimeString('zh-CN', {hour12: false, hour: '2-digit', minute: '2-digit'})}${unknown ? ` · 已排除 ${unknown} 条日期未知记录` : ''}`;
  }
  function fixReplayLinks(url) {
    if (!url) return;
    try { const parsed = new URL(url); if (!['http:', 'https:'].includes(parsed.protocol)) return; document.querySelectorAll('[data-replay-link]').forEach(link => { link.href = parsed.href; }); } catch (_) {}
  }
  async function refresh() {
    if (fetching) return; fetching = true; byId('qc-team-refresh').disabled = true;
    const abort = new AbortController(), timer = setTimeout(() => abort.abort(), 30000);
    try {
      const response = await fetch('/api/qc/workflow', {cache: 'no-store', signal: abort.signal});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const result = await response.json();
      if (!Array.isArray(result.members) || !Array.isArray(result.assignments)) throw new Error('任务接口格式不完整');
      const rosterChanged = JSON.stringify(data.members.map(member => [member.id, member.name])) !== JSON.stringify(result.members.map(member => [member.id, member.name]));
      data = {...result, assignments: result.assignments.map(row => ({...row, assignee: row.assignee ?? row.member_id, document_status: row.document_status ?? row.annotation_status, document_version: row.document_version ?? row.annotation_version}))};
      if (operatorId && !operator()) {
        const scope = byId('qc-team-scope');
        if (scope.value === 'mine' || scope.value === `member:${operatorId}`) scope.value = 'all';
        // Use the normal identity switch so an old reviewer's draft stays in
        // its own branch. A busy workbench declines; retry on the next poll.
        if (window.VLNQC?.setOperator(null) !== false) {
          operatorId = '';
          try { localStorage.removeItem(storageKey); } catch (_) {}
        }
      }
      const pickerFocused = document.activeElement === byId('qc-team-operator') || document.activeElement === byId('qc-team-scope');
      if (rosterChanged || !pickerFocused) renderPicker(); renderMembers(); renderRows(); fixReplayLinks(data.links?.replay_url);
      if (!operatorId || operator()) window.VLNQC?.setOperator(operator(), false);
      const selected = new URL(location.href).searchParams.get('session');
      const selectedRow = data.assignments.find(row => row.session_id === selected);
      if (selectedRow?.title && byId('session-title')) byId('session-title').textContent = selectedRow.title;
      window.VLNQC?.sharedUpdate(selectedRow);
    } catch (error) {
      const message = byId('qc-team-message'); message.dataset.state = 'error';
      message.textContent = `共享任务暂不可用（${error.name === 'AbortError' ? '请求超时' : error.message}）。保留上次列表，未覆盖本地编辑；原有单条质检仍可使用。`;
    } finally { clearTimeout(timer); fetching = false; byId('qc-team-refresh').disabled = false; }
  }
  byId('qc-team-operator').onchange = () => {
    const previous = operatorId;
    operatorId = byId('qc-team-operator').value;
    if (window.VLNQC?.setOperator(operator()) === false) { operatorId = previous; byId('qc-team-operator').value = previous; return; }
    try { localStorage.setItem(storageKey, operatorId); } catch (_) {}
    byId('qc-team-scope').value = operatorId ? 'mine' : 'all'; renderMembers(); renderRows();
  };
  ['qc-team-scope', 'qc-team-status'].forEach(id => { byId(id).onchange = renderRows; });
  const saveDates = () => {
    try { localStorage.setItem(dateStorageKey, JSON.stringify({from: byId('qc-team-date-from').value, to: byId('qc-team-date-to').value})); } catch (_) {}
    renderRows();
  };
  ['qc-team-date-from', 'qc-team-date-to'].forEach(id => { byId(id).oninput = saveDates; byId(id).onchange = saveDates; });
  byId('qc-team-date-clear').onclick = () => { byId('qc-team-date-from').value = ''; byId('qc-team-date-to').value = ''; saveDates(); };
  byId('qc-team-query').oninput = renderRows; byId('qc-team-refresh').onclick = refresh;
  window.VLNQCCollaboration = {operator, refresh};
  document.addEventListener('vln:qc-saved', refresh);
  window.addEventListener('focus', refresh);
  setInterval(() => { if (!document.hidden) refresh(); }, 10000); refresh();
})();
