'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmt = value => new Intl.NumberFormat('zh-CN').format(Number(value || 0));
  const fmtHours = value => `${Number(value || 0).toFixed(2)} 小时`;
  const fmtBytes = value => { const n = Number(value || 0); return n >= 1024 ** 3 ? `${(n / 1024 ** 3).toFixed(2)} GiB` : `${(n / 1024 ** 2).toFixed(1)} MiB`; };
  const fmtDuration = value => {
    const seconds = Math.max(0, Math.round(Number(value || 0)));
    if (seconds < 60) return `${seconds} 秒`;
    const minutes = Math.floor(seconds / 60);
    const rest = seconds % 60;
    return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分钟`;
  };
  const statusText = value => ({pass:'通过',fail:'未通过',error:'错误',not_scanned:'未检查',needs_review:'待复核'}[value] || value || '未检查');
  const timelineStatus = value => value === 'pass' ? 'pass' : value === 'fail' || value === 'error' ? 'fail' : value === 'not_scanned' || value === 'needs_review' ? 'pending' : 'unknown';
  const timeLabel = minute => {
    const total = Math.max(0, Math.min(1439, Math.round(Number(minute || 0))));
    return `${String(Math.floor(total / 60)).padStart(2, '0')}:${String(total % 60).padStart(2, '0')}`;
  };
  let selectedTimelineDate = '';

  async function load() {
    const params = new URLSearchParams();
    if ($('start').value) params.set('start', $('start').value);
    if ($('end').value) params.set('end', $('end').value);
    $('state').textContent = '正在加载…';
    try {
      const response = await fetch(`/api/qc/analytics?${params}`, {cache:'no-store'});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      render(await response.json());
      $('state').textContent = `更新于 ${new Date().toLocaleString('zh-CN')}`;
    } catch (error) {
      $('state').textContent = `分析数据加载失败：${error.message}`;
      renderTimeline([]);
    }
  }

  function render(data) {
    const s = data.summary || {};
    const cards = [['回流记录',fmt(s.records),'条'],['原始数据量',fmtBytes(s.bytes),''],['录制时长',fmtHours(s.hours),''],['已标注',fmt(s.annotated),'条'],['未标注',fmt(s.unannotated),'条'],['质检通过',fmt(s.qc_passed),'条'],['质检未通过',fmt(s.qc_failed),'条'],['转换完成',fmt(s.converted),'条']];
    $('cards').innerHTML = cards.map(([label,value,sub]) => `<div class="card"><small>${esc(label)}</small><strong>${esc(value)}</strong><div class="sub">${esc(sub)}</div></div>`).join('');
    renderBars('quality', Object.entries(data.quality || {}).map(([label,count]) => ({label:{normal:'正常',flawed:'瑕疵',error:'错误',pending:'待质检',unknown:'未填写'}[label] || label,count})));
    renderBars('tasks', data.task_types || []);
    renderBars('failures', data.failure_reasons || []);
    renderBars('categories', data.categories || []);
    const daily = data.daily || [];
    $('daily').classList.toggle('empty', !daily.length);
    $('daily').innerHTML = daily.length ? `<div class="daily-grid"><div class="head">日期</div><div class="head">记录</div><div class="head">时长</div><div class="head">已标注</div><div class="head">质检通过</div><div class="head">已转换</div>${daily.map(item => `<div>${esc(item.date)}</div><div class="num">${fmt(item.records)}</div><div class="num">${fmtHours(item.hours)}</div><div class="num">${fmt(item.annotated)}</div><div class="num">${fmt(item.qc_passed)}</div><div class="num">${fmt(item.converted)}</div>`).join('')}</div>` : '暂无数据';
    renderTimeline(data.timeline || []);
    const records = data.records || [];
    $('records').classList.toggle('empty', !records.length);
    $('records').innerHTML = records.length ? `<table><thead><tr><th>录制</th><th>日期</th><th>开始时间</th><th>时长</th><th>任务</th><th>标注</th><th>质检</th><th>转换</th></tr></thead><tbody>${records.map(row => `<tr><td>${esc(row.title || row.id)}</td><td>${esc(row.recorded_date)}</td><td>${esc(row.start_at ? timeLabel(Number(row.start_at.slice(11, 13)) * 60 + Number(row.start_at.slice(14, 16))) : '时间未知')}</td><td>${fmtDuration(row.duration_s)}</td><td>${esc((row.task_types || []).join('、') || '未标注')}</td><td>${esc(row.annotation_status || 'draft')}</td><td><span class="status ${row.qc_status === 'pass' ? 'pass' : row.qc_status === 'fail' ? 'fail' : 'pending'}">${esc(statusText(row.qc_status))}</span></td><td>${esc(row.conversion_status || '未排队')}</td></tr>`).join('')}</tbody></table>` : '暂无数据';
  }

  function renderBars(id, values) {
    const root = $(id);
    values = values.filter(item => Number(item.count) > 0);
    root.classList.toggle('empty', !values.length);
    if (!values.length) { root.textContent = id === 'failures' ? '暂无失败记录' : '暂无数据'; return; }
    const max = Math.max(...values.map(item => Number(item.count)));
    root.innerHTML = values.slice(0, 20).map(item => `<div class="bar-row"><div class="bar-label" title="${esc(item.label)}">${esc(item.label)}</div><div class="bar-track"><div class="bar-fill" style="width:${Math.max(2, Number(item.count) / max * 100)}%"></div></div><div class="bar-count">${fmt(item.count)}</div></div>`).join('');
  }

  function renderTimeline(days) {
    const select = $('timelineDate');
    const root = $('episodeTimeline');
    const summary = $('timelineSummary');
    const records = $('timelineRecords');
    if (!Array.isArray(days) || !days.length) {
      select.innerHTML = '<option>暂无精确时间</option>';
      select.disabled = true;
      summary.innerHTML = '<span class="timeline-muted">暂无可用的精确录制时间。日期或时间不完整的记录仍保留在上方汇总中。</span>';
      root.className = 'episode-timeline empty';
      root.textContent = '暂无可用的精确录制时间';
      records.innerHTML = '';
      return;
    }
    select.disabled = false;
    select.innerHTML = days.map(day => `<option value="${esc(day.date)}">${esc(day.date)}（${fmt(day.episode_count)} 个 Episode）</option>`).join('');
    if (!days.some(day => day.date === selectedTimelineDate)) selectedTimelineDate = days[days.length - 1].date;
    select.value = selectedTimelineDate;
    select.onchange = () => { selectedTimelineDate = select.value; renderTimeline(days); };
    const day = days.find(item => item.date === selectedTimelineDate) || days[days.length - 1];
    const activePct = day.span_s ? Math.min(100, Number(day.active_s) / Number(day.span_s) * 100) : 0;
    const idlePct = day.span_s ? Math.max(0, 100 - activePct) : 0;
    summary.innerHTML = `<div class="timeline-stat"><small>Episode</small><strong>${fmt(day.episode_count)}</strong></div><div class="timeline-stat"><small>执行时长</small><strong>${esc(fmtDuration(day.active_s))}</strong></div><div class="timeline-stat"><small>首个开始</small><strong>${esc(timeLabel(day.episodes[0].start_minute))}</strong></div><div class="timeline-stat"><small>最后结束</small><strong>${esc(timeLabel(day.episodes.reduce((max, item) => Math.max(max, item.end_minute), 0)))}</strong></div><div class="timeline-composition"><div class="composition-label"><span>时间构成</span><span>执行 ${activePct.toFixed(1)}% · 空闲 ${idlePct.toFixed(1)}%</span></div><div class="composition-track"><i class="composition-active" style="width:${activePct}%"></i><i class="composition-idle" style="width:${idlePct}%"></i></div></div>`;

    const starts = day.episodes.map(item => Number(item.start_minute));
    const ends = day.episodes.map(item => Number(item.end_minute));
    const min = Math.max(0, Math.floor(Math.min(...starts) / 30) * 30);
    const max = Math.min(1440, Math.max(min + 60, Math.ceil(Math.max(...ends) / 30) * 30));
    const span = Math.max(1, max - min);
    const ticks = [];
    for (let minute = min; minute <= max; minute += 30) ticks.push(`<span style="left:${((minute - min) / span) * 100}%">${esc(timeLabel(minute))}</span>`);
    const bars = day.episodes.map((item, index) => {
      const left = Math.max(0, Math.min(100, (Number(item.start_minute) - min) / span * 100));
      const width = Math.max(0.7, Math.min(100 - left, (Number(item.end_minute) - Number(item.start_minute)) / span * 100));
      const label = `${item.title || item.id} · ${timeLabel(item.start_minute)}–${timeLabel(item.end_minute)} · ${fmtDuration(item.duration_s)}`;
      return `<button class="episode-bar ${timelineStatus(item.qc_status)}" style="left:${left}%;width:${width}%" title="${esc(label)}" aria-label="${esc(label)}"><span>${index + 1}</span></button>`;
    }).join('');
    root.className = 'episode-timeline';
    root.innerHTML = `<div class="timeline-axis">${ticks.join('')}</div><div class="timeline-track"><div class="timeline-gridlines">${ticks.map((_, index) => `<i style="left:${(index / Math.max(1, ticks.length - 1)) * 100}%"></i>`).join('')}</div>${bars}</div><div class="timeline-caption">横轴为北京时间；Episode 按开始时间排序，悬停色块可查看任务和时长。</div>`;
    records.innerHTML = `<div class="timeline-table-wrap"><table class="timeline-table"><thead><tr><th>#</th><th>Episode</th><th>机器人</th><th>开始</th><th>结束</th><th>时长</th><th>质检</th></tr></thead><tbody>${day.episodes.map((item, index) => `<tr><td>${index + 1}</td><td title="${esc(item.title || item.id)}">${esc(item.title || item.id)}</td><td>${esc(item.robot_id || '未知')}</td><td>${esc(timeLabel(item.start_minute))}</td><td>${esc(timeLabel(item.end_minute))}</td><td>${esc(fmtDuration(item.duration_s))}</td><td><span class="status ${timelineStatus(item.qc_status)}">${esc(statusText(item.qc_status))}</span></td></tr>`).join('')}</tbody></table></div>`;
  }

  $('apply').onclick = load;
  $('refresh').onclick = load;
  load();
})();
