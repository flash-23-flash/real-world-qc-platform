'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const node = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = String(text); return e; };
  const finite = value => typeof value === 'number' && Number.isFinite(value);
  const number = (value, digits = 2) => finite(value) ? value.toLocaleString('zh-CN', {maximumFractionDigits: digits}) : '—';
  const bytes = value => !finite(value) ? '—' : value < 1048576 ? `${number(value / 1024, 1)} KiB` : value < 1073741824 ? `${number(value / 1048576, 1)} MiB` : `${number(value / 1073741824, 2)} GiB`;
  const clock = value => { const ms = Math.round(Math.max(0, Number(value) || 0) * 1000); const sec = Math.floor(ms / 1000); return `${String(Math.floor(sec / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}.${String(ms % 1000).padStart(3, '0')}`; };
  const time = value => { if (!value) return '时间未提供'; const d = new Date(value); return Number.isNaN(d.getTime()) ? String(value) : d.toLocaleString('zh-CN', {hour12: false}); };
  const sessionTitle = s => typeof s.title==='string' && s.title.trim() && !/^[?\uFFFD\s]+$/.test(s.title) ? s.title : `${time(s.started_at)} · ${s.robot_id || '真机录制'}`;
  const kind = topic => ['image','depth'].includes(topic.kind) ? 'image' : ['pose','path','tf'].includes(topic.kind) ? 'pose' : topic.kind === 'joints' || /joint|gripper|夹爪/i.test(`${topic.topic} ${topic.type}`) ? 'joint' : 'other';
  const labelStatus = status => ({ready:'已就绪',not_indexed:'等待索引',indexing:'建立索引中',copying:'下载中',video_only:'仅视频回放',raw_unavailable:'原始包不可用',error:'处理失败',ok:'有数据',empty:'无历史样本',unsupported:'暂不支持解码',decode_error:'解码失败'}[status] || String(status || '状态未提供'));
  const state = {sessions:[], id:null, meta:null, topics:[], selected:new Set(), inspector:null, samples:new Map(), generation:0, seekVersion:0, controller:null, metaController:null, trajectoryController:null, trajectoryVersion:0, groups:[], activeGroup:null, desired:0, rendered:0, duration:0, playing:false, anchor:0, anchorT:0, lastFetch:0, inFlight:false, raf:0, debounce:0, imageControllers:new Map(), objectUrls:new Set(), view:null, pointer:null, tab:'fields', pollBusy:false, listGeneration:0, videos:[]};
  const topicById = id => state.topics.find(t => t.id === id);
  const posePriority = topic => /(^|\/)tracked_pose$/.test(topic.topic) ? 0 : /(^|\/)odom$/.test(topic.topic) ? 1 : /Odometry$/.test(topic.type) ? 2 : /base.*pose|robot.*pose|localization.*pose/.test(topic.topic) ? 3 : 10;
  const imagePriority = topic => /head.*\/color\//.test(topic.topic) ? 0 : /chassis.*\/color\//.test(topic.topic) ? 1 : /head.*\/depth\//.test(topic.topic) ? 2 : /camera1\//.test(topic.topic) ? 3 : 10;
  // Numbered USB placement follows the recorder UI convention, not calibrated
  // camera extrinsics. Keep the original topic labels and image orientation.
  const gripperDisplaySide = topic => {
    const name=String(topic.topic||'');
    if(/(^|\/)camera1\/usb_cam1\//.test(name)||/(?:left.*(?:wrist|gripper)|(?:wrist|gripper).*left)/i.test(name))return 'left';
    if(/(^|\/)camera3\/usb_cam3\//.test(name)||/(?:right.*(?:wrist|gripper)|(?:wrist|gripper).*right)/i.test(name))return 'right';
    return '';
  };
  const trajectoryPanel=document.querySelector('.trajectory-panel');
  function orderedCameraTopics(topics) {
    const sorted=[...topics].sort((a,b)=>imagePriority(a)-imagePriority(b));
    const left=sorted.find(t=>gripperDisplaySide(t)==='left'),right=sorted.find(t=>gripperDisplaySide(t)==='right');
    if(!left||!right)return sorted;
    const middle=sorted.filter(t=>t!==left&&t!==right);
    return [left,...middle.slice(0,2),right,...middle.slice(2)];
  }
  // Head depth is selected alongside the four review RGB views.
  // Chest RGB remains opt-in and is never used as a default fallback.
  function isEx002Recording(session, topics) {
    const model = String(session.robot_type || '') + ' ' + String(session.robot_id || '');
    if (/ex002/i.test(model)) return true;
    if (/ex001/i.test(model)) return false;
    return topics.some(t => /^\/camera\/(head_(?:stereo_)?(?:left|right)_eye|head_stereo_eye|(?:left|right)_wrist)\//.test(t.topic));
  }
  function defaultCameraTopics(topics, ex002) {
    if (ex002) {
      const available = topics.filter(t => kind(t) === 'image' && Number(t.message_count) > 0);
      const rgb = available.filter(t => t.kind === 'image' && !/depth/i.test(t.topic));
      const head = [/\/head_stereo_eye\/rgb\//, /\/head_stereo_eye\/rgb$/, /head.*\/(?:rgb|color)\//,
        /\/head_stereo_left_eye\//, /\/head_left_eye\//, /\/head_stereo_right_eye\//, /\/head_right_eye\//]
        .map(pattern => rgb.find(t => pattern.test(t.topic))).find(Boolean);
      const depth = available.find(t => /head.*\/depth(?:\/|$)/i.test(t.topic));
      const wrist = side => rgb.find(t => /wrist|gripper/i.test(t.topic) && gripperDisplaySide(t) === side);
      return [head, depth, wrist('left'), wrist('right')].filter(Boolean);
    }
    const rgb=topics.filter(t=>t.kind==='image'&&!/depth|chest/i.test(t.topic));
    const chosen=[];
    for(const matches of [t=>gripperDisplaySide(t)==='left',t=>/head.*\/(?:color|rgb)\//i.test(t.topic),t=>/chassis.*\/(?:color|rgb)\//i.test(t.topic),t=>gripperDisplaySide(t)==='right']) {
      const candidate=rgb.find(t=>matches(t)&&!chosen.includes(t));
      if(candidate)chosen.push(candidate);
    }
    // Unknown rigs still get one useful RGB preview, not every image topic.
    if(!chosen.length&&rgb.length)chosen.push([...rgb].sort((a,b)=>imagePriority(a)-imagePriority(b))[0]);
    const headDepth=topics.find(t=>(t.kind==='depth'||(t.kind==='image'&&/depth/i.test(t.topic)))&&/head/i.test(t.topic));
    if(headDepth)chosen.push(headDepth);
    return orderedCameraTopics(chosen);
  }
  // PAUSE_DETECTION_START: pure sampled-pose heuristic, not a task-success label.
  function detectStationaryIntervals(points, duration) {
    const intervals = [], minDuration = 2, maxGap = 2.5;
    const angle = (a,b) => Math.abs(Math.atan2(Math.sin(a-b),Math.cos(a-b)));
    const valid = p => p && ['t','x','y','yaw'].every(k => typeof p[k] === 'number' && Number.isFinite(p[k])) && p.t >= 0 && p.t <= duration;
    let run = [];
    const flush = () => {
      if(run.length >= 3 && run[run.length-1].t-run[0].t >= minDuration)
        intervals.push({start:run[0].t,end:run[run.length-1].t,samples:run.length});
      run = [];
    };
    for(const point of points || []) {
      // Do not sort, fill gaps, extrapolate beyond recorded poses, or accept missing yaw.
      if(!valid(point)) { flush(); continue; }
      const previous = run[run.length-1];
      if(!previous) { run = [point]; continue; }
      const dt = point.t-previous.t;
      if(dt <= 0 || dt > maxGap || Math.hypot(point.x-previous.x,point.y-previous.y)/dt > .025 || angle(point.yaw,previous.yaw)/dt > .05) {
        flush(); run = [point]; continue;
      }
      // Limit accumulated drift too: slow driving/turning must not become a long stop.
      if(Math.hypot(point.x-run[0].x,point.y-run[0].y) > .06 || angle(point.yaw,run[0].yaw) > .12) {
        flush(); run = [previous];
      }
      run.push(point);
    }
    flush();
    return intervals;
  }
  // PAUSE_DETECTION_END
  function renderPauseMarkers(message) {
    const track = $('pause-markers'), summary = $('pause-summary');
    if(!track || !summary) return;
    track.replaceChildren();track.removeAttribute('title');
    if(message) { summary.textContent=message; return; }
    const topic=topicById($('trajectory-topic').value);
    if(!state.meta || !state.activeGroup) { summary.textContent='停顿提示 · 暂无可用位姿'; return; }
    if(topic?.kind !== 'pose') { summary.textContent='停顿提示 · 请切换到实际位姿话题（路径不能判断停顿）'; return; }
    if(posePriority(topic) >= 10 || /arm|cmd|command|goal|target/i.test(topic.topic)) { summary.textContent='停顿提示 · 请切换到机器人定位或里程计（不使用机械臂或目标位姿）'; return; }
    const points=state.activeGroup.pausePoints || state.activeGroup.points;
    if(!points.some(p=>finite(p?.yaw))) { summary.textContent='停顿提示 · 缺少朝向，无法区分静止和原地转向'; return; }
    const intervals=detectStationaryIntervals(points,state.duration);
    summary.textContent=intervals.length ? `疑似停顿 ${intervals.length} 段 · ≥ 2 秒` : '未识别到 ≥ 2 秒停顿（不代表全程运动）';
    track.title=`依据 ${topic.topic} · ${state.activeGroup.frame_id || '未提供坐标系'}；位姿抽样估计：速度 ≤ 0.025 m/s、转速 ≤ 0.05 rad/s，采样间隔 ≤ 2.5 秒。请结合画面复核；空白处也可能缺少数据。`;
    for(const interval of intervals) {
      const button=node('button','pause-marker');
      button.type='button';button.style.left=`${100*interval.start/state.duration}%`;
      button.style.width=`${100*(interval.end-interval.start)/state.duration}%`;
      button.title=`疑似停顿 ${clock(interval.start)} — ${clock(interval.end)} · ${(interval.end-interval.start).toFixed(1)} 秒 · ${interval.samples} 个位姿样本；点击定位开始时刻`;
      button.setAttribute('aria-label',button.title);
      button.addEventListener('click',()=>{pause();scheduleSeek(interval.start,true);});
      track.append(button);
    }
  }
  const jointPriority = topic => topic.topic === '/joint_states' ? 0 : /gripper.*joint_states/.test(topic.topic) ? 1 : /arm.*joint_states/.test(topic.topic) ? 2 : 10;
  const apiPath = suffix => `/api/timeline/${encodeURIComponent(state.id)}${suffix || ''}`;
  function controlPanel() {
    let panel=$('control-timeline');
    if(!panel){panel=node('div','control-timeline');panel.id='control-timeline';$('seek').before(panel);}
    return panel;
  }
  async function loadControlEvents(generation) {
    const panel=controlPanel();panel.replaceChildren(node('div','control-note','接管标记 · 正在读取控制日志…'));
    try {
      const data=await json(apiPath('/control-events'));
      if(generation!==state.generation)return;
      panel.replaceChildren();
      const events=Array.isArray(data.events)?data.events:[];
      const starts=events.filter(e=>e.kind==='keyboard_takeover_started');
      panel.append(node('div','control-note',starts.length?`人工接管 ${starts.length} 次 · 点击标记定位`:(events.length?'控制权事件 · 点击标记定位':'接管标记 · 未找到明确证据')));
      const track=node('div','control-track');track.setAttribute('aria-label','人工接管时间标记');
      for(const span of data.manual_intervals||[]){
        if(!finite(span.start)||!finite(span.end)||span.end<span.start)continue;
        const band=node('div','control-band');band.style.left=`${100*span.start/state.duration}%`;band.style.width=`${100*(span.end-span.start)/state.duration}%`;
        band.title=`人工控制请求区间 ${clock(span.start)} — ${clock(span.end)}${span.closed?'':'（至录制结束未见归还标志）'}`;track.append(band);
      }
      const links=node('div','control-links');
      for(const event of events){
        if(!finite(event.t)||event.t>state.duration)continue;
        const title=`${event.label} ${clock(event.t)} · ${event.source_file}:${event.source_line}`;
        const seek=()=>{pause();scheduleSeek(event.t,true);};
        const marker=node('button',`control-marker ${event.kind==='keyboard_takeover_started'?'takeover':''}`);
        marker.type='button';marker.style.left=`${100*event.t/state.duration}%`;marker.title=title;marker.setAttribute('aria-label',title);marker.addEventListener('click',seek);track.append(marker);
        const link=node('button','control-event-link',`${clock(event.t)} ${event.label}`);link.type='button';link.title=title;link.addEventListener('click',seek);links.append(link);
      }
      if(events.length)panel.append(track,links);
      panel.append(node('div','control-note',data.note||''));
    }catch(e){if(generation===state.generation)panel.replaceChildren(node('div','control-note',`接管标记读取失败：${e.message}`));}
  }
  function safeUrl(value) { if (typeof value !== 'string' || !value) return null; try { const url = new URL(value, location.origin); return url.origin === location.origin && ['http:','https:'].includes(url.protocol) ? url.href : null; } catch { return null; } }
  function readRetryDelay(ms, signal) {
    return new Promise((resolve,reject)=>{
      if(signal?.aborted){reject(new DOMException('Read cancelled','AbortError'));return;}
      const finish=()=>{signal?.removeEventListener('abort',cancel);resolve();};
      const timer=setTimeout(finish,ms);
      const cancel=()=>{clearTimeout(timer);signal?.removeEventListener('abort',cancel);reject(new DOMException('Read cancelled','AbortError'));};
      signal?.addEventListener('abort',cancel,{once:true});
    });
  }
  // GET only. A busy preview slot is transient, not a corrupt image. Do not
  // replay writes or weaken server limits; retry at most three times (<9s wait).
  async function readOnlyFetch(url, {signal,cache='no-store',onRetry}={}) {
    for(let attempt=0;;attempt++) {
      if(signal?.aborted)throw new DOMException('Read cancelled','AbortError');
      const response=await fetch(url,{method:'GET',cache:attempt?'no-store':cache,signal});
      if(![429,502,503,504].includes(response.status)||attempt>=3)return response;
      const header=response.headers.get('Retry-After');
      const suggested=header===null?NaN:/^\d+(?:\.\d+)?$/.test(header.trim())?Number(header)*1000:Date.parse(header)-Date.now();
      const delay=Math.min(3000,Math.max(600*2**attempt,Number.isFinite(suggested)?suggested:0));
      try{await response.body?.cancel();}catch{}
      onRetry?.(attempt+1,delay,response.status);
      await readRetryDelay(delay,signal);
    }
  }
  async function json(url, signal) { const r = await readOnlyFetch(url, {signal,onRetry:attempt=>{if(!signal?.aborted&&url.includes('/snapshot?')){$('snapshot-state').textContent=`服务器繁忙，正在等待重试（${attempt}/3）`;$('snapshot-state').className='pill blue';}}}); if (!r.ok) { let message; try { const body = await r.json(); message = body.error || body.message; } catch {} const error=new Error(message || `HTTP ${r.status}`);error.status=r.status;throw error; } const result = await r.json(); if (!result || typeof result !== 'object') throw new Error('接口未返回有效 JSON'); return result; }
  function health(status, text) { $('health').dataset.state = status; $('health-text').textContent = text; }
  function notice(text, error = false) { $('notice').hidden = !text; $('notice').textContent = text || ''; $('notice').classList.toggle('error', error); }
  function toast(text, error = false) { $('toast').textContent = text; $('toast').classList.toggle('error',error); $('toast').hidden = false; clearTimeout(toast.timer); toast.timer = setTimeout(() => $('toast').hidden = true, 4000); }
  function pill(text, cls = '') { return node('span', `pill ${cls}`, text); }
  function sessionClass(status) { return status === 'ready' ? 'ready' : status === 'error' ? 'error' : 'warning'; }
  // Collection statistics share the unfiltered catalog with both replay and QC.
  // Never infer a collection date from a display title, file mtime or QC status.
  const COLLECTION_DAY_MS = 86400000;
  const collectionState = {loaded:false, error:'', syncedAt:null, range:'30', robot:'', start:'', end:'', signature:'', robotsSignature:'', chartRange:''};
  function collectionDateMs(value) {
    if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
    const [year,month,day] = value.split('-').map(Number);
    if (year < 1 || month < 1 || month > 12 || day < 1 || day > 31) return null;
    const stamp = new Date(0); stamp.setUTCFullYear(year,month-1,day); stamp.setUTCHours(0,0,0,0);
    return stamp.getUTCFullYear() === year && stamp.getUTCMonth() === month-1 && stamp.getUTCDate() === day ? stamp.getTime() : null;
  }
  const collectionDateString = stamp => new Date(stamp).toISOString().slice(0,10);
  const collectionToday = () => collectionDateString(Date.now()+8*3600000);
  function collectionRecordingDate(row) {
    const value = typeof row?.started_at === 'string' ? row.started_at.trim() : '';
    if (collectionDateMs(value) !== null) return {date:value, source:'started_at_date_only'};
    const match = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?(Z|[+-]\d{2}:?\d{2})$/.exec(value);
    if (match && collectionDateMs(match[1]) !== null && +match[2] < 24 && +match[3] < 60 && +(match[4]||0) < 60) {
      const offset = match[6] === 'Z' ? 'Z' : match[6].replace(/^([+-]\d{2})(\d{2})$/, '$1:$2');
      const parts = offset === 'Z' ? [0,0] : offset.slice(1).split(':').map(Number);
      if (parts[0] < 24 && parts[1] < 60) {
        const stamp = Date.parse(`${match[1]}T${match[2]}:${match[3]}:${match[4]||'00'}.${(match[5]||'').padEnd(3,'0').slice(0,3)}${offset}`);
        if (Number.isFinite(stamp)) { const date=collectionDateString(stamp+8*3600000);if(collectionDateMs(date)!==null)return {date,source:'started_at'}; }
      }
    }
    // Same date-only fallback as qc_workflow.recording_date_fields; naive
    // metadata timestamps are deliberately not assigned a guessed timezone.
    const id = /(?:^|_)(20\d{2})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?:_|$)/.exec(String(row?.id || row?.session_id || ''));
    if (id) {
      const date = `${id[1]}-${id[2]}-${id[3]}`;
      if (collectionDateMs(date) !== null && +id[4] < 24 && +id[5] < 60 && +id[6] < 60) return {date,source:'session_id'};
    }
    return {date:null,source:'unknown'};
  }
  function aggregateCollection(sessions, options = {}) {
    const seen = new Set(), records = [], robots = new Set();
    let duplicateCount = 0, invalidIdCount = 0;
    for (const session of Array.isArray(sessions) ? sessions : []) {
      const id = typeof session?.id === 'string' ? session.id.trim() : '';
      if (!id) { invalidIdCount++; continue; }
      if (seen.has(id)) { duplicateCount++; continue; }
      seen.add(id);
      const robot = typeof session.robot_id === 'string' ? session.robot_id.trim() : '';
      robots.add(robot);
      records.push({...collectionRecordingDate(session), robot, duration:finite(session.duration_s) && session.duration_s >= 0 ? session.duration_s : null});
    }
    const selected = records.filter(row => !options.robot || row.robot === (options.robot === '__unknown__' ? '' : options.robot));
    const today = collectionDateMs(options.today) !== null ? options.today : collectionToday();
    const weekStart = collectionDateString(collectionDateMs(today)-6*COLLECTION_DAY_MS);
    const dates = selected.map(row => row.date).filter(Boolean).sort();
    let start, end, error = '';
    if (options.range === 'custom') {
      start = options.start || ''; end = options.end || '';
      if (collectionDateMs(start) === null || collectionDateMs(end) === null) error = '请选择有效的开始和结束日期。';
      else if (start > end) error = '开始日期不能晚于结束日期，请调整日期范围。';
    } else if (options.range === 'all') {
      start = dates[0] || today; end = dates[dates.length-1] || today;
    } else {
      end = today; start = collectionDateString(collectionDateMs(today)-(options.range === '7' ? 6 : 29)*COLLECTION_DAY_MS);
    }
    const inRange = error ? [] : selected.filter(row => row.date && row.date >= start && row.date <= end);
    const byDate = new Map();
    for (const row of inRange) {
      const day = byDate.get(row.date) || {date:row.date,count:0,duration_s:0,unknown_duration:0};
      day.count++;
      if (row.duration === null) day.unknown_duration++; else day.duration_s += row.duration;
      byDate.set(row.date,day);
    }
    const daily = [];
    if (!error) {
      const span = Math.round((collectionDateMs(end)-collectionDateMs(start))/COLLECTION_DAY_MS)+1;
      // Bound DOM work for corrupt dates or accidentally enormous custom ranges.
      if (span > 3660) error = '日期跨度超过 10 年，请缩小范围查看每日数据。';
      else for (let i=0;i<span;i++) {
        const date = collectionDateString(collectionDateMs(start)+i*COLLECTION_DAY_MS);
        daily.push(byDate.get(date) || {date,count:0,duration_s:0,unknown_duration:0});
      }
    }
    return {daily,start,end,error,robots:[...robots].sort(),duplicateCount,invalidIdCount,
      totalCount:selected.length, rangeCount:inRange.length,
      rangeDuration:inRange.reduce((sum,row)=>sum+(row.duration ?? 0),0), rangeUnknownDuration:inRange.filter(row=>row.duration === null).length,
      todayCount:selected.filter(row=>row.date === today).length,
      weekCount:selected.filter(row=>row.date && row.date >= weekStart && row.date <= today).length,
      unknownDateCount:selected.filter(row=>!row.date).length,
      fallbackDateCount:selected.filter(row=>row.source === 'session_id').length};
  }
  const collectionDuration = seconds => seconds >= 3600 ? `${number(seconds/3600,1)} 小时` : `${number(seconds/60,1)} 分钟`;
  function mountCollectionStats() {
    const workspace = document.querySelector('.workspace');
    if (!workspace || $('collection-stats')) return;
    const panel = node('details','panel collection-stats'); panel.id='collection-stats'; panel.open=true;
    const summary = node('summary','collection-heading');
    const title = node('span','collection-heading-title','每日采集统计');
    const caption = node('span','collection-caption','按原始录制日期 · 北京时间');
    const badge = node('span','collection-badge','读取中'); badge.id='collection-badge';
    summary.append(title,caption,badge); panel.append(summary);
    const body = node('div','collection-body'), controls = node('div','collection-controls');
    const rangeLabel=node('label','','统计范围'), range=node('select'); range.id='collection-range';
    for (const [value,text] of [['7','近 7 天'],['30','近 30 天'],['all','全部日期'],['custom','自定义日期']]) { const option=node('option','',text);option.value=value;range.append(option); }
    range.value=collectionState.range;rangeLabel.append(range);controls.append(rangeLabel);
    const robotLabel=node('label','','机器人'),robot=node('select');robot.id='collection-robot';const all=node('option','','全部机器人');all.value='';robot.append(all);robotLabel.append(robot);controls.append(robotLabel);
    const dates=node('div','collection-dates');dates.id='collection-dates';dates.hidden=true;
    for (const [id,label] of [['start','开始日期'],['end','结束日期']]) { const l=node('label','',label),input=node('input');input.type='date';input.id=`collection-${id}`;l.append(input);dates.append(l); }
    controls.append(dates);
    const refresh=node('button','quiet','↻ 刷新统计');refresh.type='button';refresh.id='collection-refresh';refresh.addEventListener('click',refreshSessions);controls.append(refresh);body.append(controls);
    const metrics=node('div','collection-metrics');
    for (const [id,label] of [['today','今日新增'],['week','近 7 天新增'],['range-count','所选区间记录'],['duration','所选区间已知时长']]) { const cell=node('div');cell.append(node('span','',label));const value=node('strong','','—');value.id=`collection-${id}`;cell.append(value);metrics.append(cell); }
    body.append(metrics);
    const message=node('p','collection-message','正在读取采集统计…');message.id='collection-message';message.setAttribute('role','status');body.append(message);
    const scroll=node('div','collection-chart-scroll');scroll.tabIndex=0;scroll.setAttribute('aria-label','每日采集柱状图，可横向滚动查看日期');
    const chart=node('div','collection-chart');chart.id='collection-chart';chart.setAttribute('role','list');chart.setAttribute('aria-label','每日新增录制记录数');scroll.append(chart);body.append(scroll);
    const details=node('details','collection-table-details');const detailsSummary=node('summary','','每日明细（含零记录日）');details.append(detailsSummary);
    const tableScroll=node('div','collection-table-scroll'),table=node('table');table.id='collection-table';const head=node('thead'),tr=node('tr');for(const text of ['录制日期（北京）','记录数','已知录制时长','时长未知']){const th=node('th','',text);th.scope='col';tr.append(th);}head.append(tr);table.append(head,node('tbody'));tableScroll.append(table);details.append(tableScroll);body.append(details);
    const notes=node('p','collection-notes');notes.id='collection-notes';body.append(notes);
    body.append(node('p','collection-scope','口径：当前平台已同步目录中的录制记录，按 ID 去重；不是任务段或 Episode 数量，不含已隔离、已删除及尚未同步的数据。筛选仅影响本图，不改变左侧任务或质检草稿。'));
    panel.append(body);workspace.prepend(panel);
    range.addEventListener('change',()=>{collectionState.range=range.value;dates.hidden=range.value!=='custom';if(range.value==='custom'&&!collectionState.start){const today=collectionToday();collectionState.start=collectionDateString(collectionDateMs(today)-29*COLLECTION_DAY_MS);collectionState.end=today;$('collection-start').value=collectionState.start;$('collection-end').value=today;}renderCollectionStats();});
    robot.addEventListener('change',()=>{collectionState.robot=robot.value;renderCollectionStats();});
    for(const id of ['start','end'])$(`collection-${id}`).addEventListener('change',()=>{collectionState[id]=$(`collection-${id}`).value;renderCollectionStats();});
  }
  function renderCollectionStats() {
    if (!$('collection-stats')) return;
    const result=aggregateCollection(state.sessions,{...collectionState,today:collectionToday()});
    const robotsSignature=JSON.stringify(result.robots);
    if(robotsSignature!==collectionState.robotsSignature){
      const select=$('collection-robot'),options=[['','全部机器人'],...result.robots.map(robot=>[robot||'__unknown__',robot||'机器人未标识'])];
      // Keep a removed robot selected rather than silently changing the filter.
      if(collectionState.robot&&!options.some(([value])=>value===collectionState.robot))options.push([collectionState.robot,`${collectionState.robot}（当前无记录）`]);
      select.replaceChildren(...options.map(([value,text])=>{const option=node('option','',text);option.value=value;return option;}));select.value=collectionState.robot;collectionState.robotsSignature=robotsSignature;
    }
    $('collection-badge').textContent=collectionState.loaded?`${number(result.totalCount,0)} 条记录`:'尚未加载';
    for(const [id,value] of [['today',result.todayCount],['week',result.weekCount],['range-count',result.rangeCount]])$(`collection-${id}`).textContent=collectionState.loaded&&!(result.error&&id==='range-count')?`${number(value,0)} 条`:'—';
    $('collection-duration').textContent=collectionState.loaded&&!result.error?(result.rangeCount===result.rangeUnknownDuration&&result.rangeCount?'时长未知':collectionDuration(result.rangeDuration)):'—';
    $('collection-duration').title=`${result.rangeUnknownDuration} 条时长未知，未计入已知时长`;
    const message=$('collection-message');message.classList.toggle('error',Boolean(collectionState.error||result.error));
    message.textContent=collectionState.error?`统计刷新失败：${collectionState.error}${collectionState.loaded?'；下方保留上次成功结果。':'；请点击“刷新统计”重试。'}`:!collectionState.loaded?'正在读取采集统计…':result.error||(!result.totalCount?'当前没有可统计的录制记录。':!result.rangeCount?'此区间暂无录制记录，可选择“全部日期”查看历史采集。':`${result.start} 至 ${result.end} · 每根柱表示当天新增的录制条数`);
    const synced=collectionState.syncedAt?new Date(collectionState.syncedAt).toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'—';
    $('collection-notes').textContent=`原始 started_at 优先；日期无法确认时仅用有效录制 ID 日期回退。当前机器人范围：ID 回退 ${result.fallbackDateCount} 条，日期未知 ${result.unknownDateCount} 条（不计入每日图）；所选区间时长未知 ${result.rangeUnknownDuration} 条。${result.duplicateCount?`重复 ID 已去重 ${result.duplicateCount} 条。`:''}${result.invalidIdCount?`无有效 ID 已排除 ${result.invalidIdCount} 条。`:''}上次同步 ${synced}（北京）。`;
    // Do not rebuild bars/table on every poll: retain focus and scroll position.
    const signature=JSON.stringify([collectionState.loaded,result.error,result.daily]);
    if(signature===collectionState.signature)return;collectionState.signature=signature;
    const chart=$('collection-chart'),tbody=$('collection-table').querySelector('tbody');chart.replaceChildren();tbody.replaceChildren();
    if(!collectionState.loaded||result.error)return;
    const max=Math.max(1,...result.daily.map(day=>day.count));
    for(const day of result.daily){
      const item=node('div','collection-day');item.setAttribute('role','listitem');
      const bar=node('button','collection-bar');bar.type='button';bar.dataset.date=day.date;bar.dataset.count=String(day.count);
      const tooltip=`${day.date}：${day.count} 条录制；已知时长 ${collectionDuration(day.duration_s)}${day.unknown_duration?`；${day.unknown_duration} 条时长未知`:''}`;
      bar.title=tooltip;bar.setAttribute('aria-label',tooltip);
      const count=node('span','collection-bar-count',day.count),track=node('span','collection-bar-track'),fill=node('i');fill.style.height=`${day.count/max*100}%`;if(!day.count)fill.className='zero';track.append(fill);
      bar.append(count,track,node('span','collection-day-label',day.date.slice(5)));bar.addEventListener('click',()=>{message.textContent=collectionState.error?`统计刷新失败，下方为上次成功结果。${tooltip}`:tooltip;message.classList.toggle('error',Boolean(collectionState.error));});item.append(bar);chart.append(item);
      const row=node('tr');row.append(node('td','mono',day.date),node('td','',day.count),node('td','',day.count===day.unknown_duration&&day.count?'—':collectionDuration(day.duration_s)),node('td','',day.unknown_duration));tbody.append(row);
    }
    const chartRange=`${result.start}/${result.end}`;
    if(collectionState.chartRange!==chartRange){collectionState.chartRange=chartRange;requestAnimationFrame(()=>{const scroll=chart.parentElement;scroll.scrollLeft=scroll.scrollWidth-scroll.clientWidth;});}
  }
  window.VLNCollectionStats=Object.freeze({recordingDate:collectionRecordingDate,aggregate:aggregateCollection,refresh:refreshSessions});
  function renderSessions() {
    $('session-count').textContent = state.sessions.length;
    const query = $('session-search').value.trim().toLowerCase();
    const rows = state.sessions.filter(s => `${s.id} ${s.title || ''} ${s.robot_id || ''}`.toLowerCase().includes(query));
    $('sessions').replaceChildren();
    if (!rows.length) { $('sessions').append(node('p','empty',state.sessions.length ? '没有匹配的录制' : '尚无本地录制。下载完成并建立索引后会显示在此处。')); return; }
    for (const s of rows) {
      const b = node('button',`session-item${state.id === s.id ? ' selected' : ''}`); b.dataset.sessionId = s.id; b.setAttribute('aria-pressed',String(state.id === s.id));
      const top = node('div','session-top'); top.append(node('strong','',s.robot_id || '机器人未标识'),pill(labelStatus(s.status),sessionClass(s.status)));
      b.append(top,node('strong','',sessionTitle(s)),node('span','run-id mono',s.id),node('div','run-meta',`${finite(s.duration_s) ? clock(s.duration_s) : '时长待索引'} · ${bytes(s.size_bytes)}`));
      b.addEventListener('click',() => { if(window.VLNQC && !window.VLNQC.canSwitch(s.id)) return; if(window.VLNAnnotations && !window.VLNAnnotations.canSwitch(s.id)) return; selectSession(s.id); window.VLNAnnotations?.selectSession(s.id); }); $('sessions').append(b);
    }
  }
  async function refreshSessions() {
    if (state.pollBusy) return; state.pollBusy = true; const version = ++state.listGeneration;
    $('refresh').disabled = true; if($('collection-refresh'))$('collection-refresh').disabled=true;
    try { const data = await json('/api/timeline/sessions'); if (version !== state.listGeneration) return; if(!Array.isArray(data.sessions))throw new Error('录制列表格式无效'); state.sessions = data.sessions; collectionState.loaded=true;collectionState.error='';collectionState.syncedAt=Date.now();renderCollectionStats();renderSessions(); const storage=data.storage_mode; health('ready',storage==='local'?'本地文件回放':storage==='cpfs'||storage==='remote'?'CPFS 远端回放':'回放服务已连接'); $('storage-label').textContent=storage==='local'?'本地数据':storage==='cpfs'||storage==='remote'?'CPFS 数据':'数据大小'; $('metric-storage').title=data.root||data.storage_root||'';const switchLink=$('storage-switch');switchLink.hidden=!['local','cpfs','remote'].includes(storage);switchLink.href=storage==='local'?'http://127.0.0.1:8092/':'http://127.0.0.1:8091/';switchLink.textContent=storage==='local'?'先看 CPFS 回放':'本机下载 / 离线版';
      if (!state.id && state.sessions.length) { const fromUrl = new URLSearchParams(location.search).get('session'); const initial = state.sessions.find(s => s.id === fromUrl) || state.sessions.find(s => s.status === 'ready') || state.sessions[0]; selectSession(initial.id); window.VLNAnnotations?.selectSession(initial.id); }
      else if (state.id && !state.meta && !state.metaLoading) { const s = state.sessions.find(s => s.id === state.id); if (s?.status === 'ready') selectSession(state.id); else if (s) renderTransfer(s); }
    } catch (e) { collectionState.error=e.message;renderCollectionStats();health('error','回放服务未连接'); notice(`无法读取录制：${e.message}。请确认时间线回放服务已启动。`,true); }
    finally { state.pollBusy = false; $('refresh').disabled = false; if($('collection-refresh'))$('collection-refresh').disabled=false; }
  }
  function cancelImages() { for (const c of state.imageControllers.values()) c.abort(); state.imageControllers.clear(); for (const url of state.objectUrls) URL.revokeObjectURL(url); state.objectUrls.clear(); }
  function resetSession() { $('control-timeline')?.remove(); pause(); clearTimeout(state.debounce); state.controller?.abort(); state.metaController?.abort(); state.trajectoryController?.abort(); cancelImages(); state.generation++; state.seekVersion++; state.trajectoryVersion++; state.inFlight=false; state.meta=null; state.topics=[];state.selected.clear();state.inspector=null;state.samples.clear();state.groups=[];state.activeGroup=null;state.view=null;state.duration=0;state.desired=0;state.rendered=0;state.videos=[]; $('video-panel').hidden=true;$('video-player').pause();$('video-player').removeAttribute('src');$('video-player').load();$('video-source').replaceChildren();$('video-download').removeAttribute('href');$('video-note').textContent=''; $('trajectory-frame').hidden=true; $('trajectory-frame').replaceChildren(); $('trajectory-topic').replaceChildren(node('option','','无位姿话题')); $('downloads').replaceChildren(); renderTopics();renderCameras();renderInspector();renderSampleTable();updateControls();drawMap();renderPauseMarkers('停顿提示 · 等待位姿');enableControls(false); }
  function renderTransfer(s) {
    const copying = s.status === 'copying' || s.status === 'not_indexed' || s.status === 'indexing'; $('transfer-strip').hidden = !copying;
    if (copying) { const done = s.downloaded_bytes ?? s.completed_bytes; const total = s.total_bytes ?? s.size_bytes; $('transfer-text').textContent = s.status === 'copying' ? `正在下载到本机${finite(done) && finite(total) ? `：${bytes(done)} / ${bytes(total)}` : '，尚不能作为完整录制回放'}` : '原始数据已发现，正在等待或建立逐消息索引；不会用不完整文件回放。'; if (finite(done) && finite(total) && total>0) $('transfer-progress').value=done/total;else $('transfer-progress').removeAttribute('value'); }
    $('session-state').textContent=labelStatus(s.status);$('session-state').className=`pill ${sessionClass(s.status)}`;
  }
  function renderVideoOnly(videos) {
    state.videos=Array.isArray(videos)?videos.filter(v=>v&&typeof v.path==='string'):[];
    const panel=$('video-panel'), player=$('video-player'), select=$('video-source'), download=$('video-download');
    select.replaceChildren(); player.pause(); player.removeAttribute('src'); player.load(); download.removeAttribute('href');
    if(!state.videos.length){panel.hidden=true;$('video-state').textContent='无可播放视频';$('video-note').textContent='目录中没有已知且完整的视频文件。';return;}
    panel.hidden=false; $('video-state').textContent=`${state.videos.length} 个视频`;$('video-state').className='pill ready';
    state.videos.forEach((item,index)=>{const option=node('option','',item.label||item.path);option.value=String(index);select.append(option);});
    const apply=()=>{const item=state.videos[Number(select.value)||0];if(!item)return;const url=`${apiPath('/video')}?${new URLSearchParams({path:item.path})}`;player.src=url;player.load();download.href=url;download.download=item.path.split('/').pop();$('video-note').textContent=`${item.path}${finite(item.size_bytes)?` · ${bytes(item.size_bytes)}`:''}`;};
    select.onchange=apply;apply();
  }
  async function loadVideoOnly(s,generation) {
    try { const data=await json(apiPath('/videos')); if(generation!==state.generation)return; renderVideoOnly(Array.isArray(data)?data:(data.videos||data.video_files)); }
    catch(e){ if(generation!==state.generation)return; renderVideoOnly([]); notice(`读取视频清单失败：${e.message}`,true); }
  }
  async function selectSession(id) {
    resetSession();state.id=id; const generation=state.generation; const s=state.sessions.find(s=>s.id===id)||{id};renderSessions();notice('');
    $('session-title').textContent=sessionTitle(s);$('session-id').textContent=id;$('metric-storage').textContent=bytes(s.size_bytes);$('metric-duration').textContent=finite(s.duration_s)?clock(s.duration_s):'—';$('metric-messages').textContent='—';renderTransfer(s);
    if (s.status && s.status !== 'ready') { if(s.status==='video_only'){notice('此记录只有已导出视频；可在下方视频播放器中拖动查看。');await loadVideoOnly(s,generation);}else notice(s.status==='raw_unavailable'?'此记录的原始 MCAP 不可用，无法建立逐话题时间线。请核对数据目录和下载状态。':`${labelStatus(s.status)}。当前不可拖动回放，列表每 8 秒自动更新。`);return; }
    state.metaController=new AbortController();state.metaLoading=true;$('snapshot-state').textContent='加载索引…';
    try { const meta=await json(apiPath(),state.metaController.signal); if(generation!==state.generation)return;state.meta=meta;state.duration=Math.max(0,Number(meta.duration_s)||0);state.topics=Array.isArray(meta.topics)?meta.topics:[];
      state.ex002 = isEx002Recording({...s,...meta}, state.topics);
      const initial=[...defaultCameraTopics(state.topics,state.ex002),...state.topics.filter(t=>kind(t)==='pose'&&Number(t.message_count)>0).sort((a,b)=>posePriority(a)-posePriority(b)).slice(0,1),...state.topics.filter(t=>kind(t)==='joint').sort((a,b)=>jointPriority(a)-jointPriority(b)).slice(0,2)]; if(!initial.length)initial.push(...state.topics.filter(t=>kind(t)!=='image').slice(0,6));state.selected=new Set(initial.map(t=>t.id));state.inspector=initial.find(t=>/gripper/.test(t.topic))?.id||initial.find(t=>kind(t)==='joint')?.id||initial[0]?.id||null;
      $('metric-duration').textContent=clock(state.duration);$('metric-messages').textContent=`${state.topics.length} / ${number(meta.message_count ?? state.topics.reduce((a,t)=>a+(t.message_count||0),0),0)}`;$('session-title').textContent=sessionTitle({...s,...meta});$('transfer-strip').hidden=true;
      $('seek').max=String(state.duration||1);$('jump-time').max=String(state.duration);$('time-ticks').replaceChildren(...Array.from({length:6},(_,i)=>node('span','',clock(state.duration*i/5).slice(0,-4))));
      renderTopics();setupTrajectoryTopics();renderCameras();renderDownloads(meta.files||s.files||[]);enableControls(state.duration>0);loadControlEvents(generation);const firstImages=initial.filter(t=>kind(t)==='image'&&finite(t.first_t)).map(t=>finite(t.preview_first_t)?t.preview_first_t:t.first_t);scheduleSeek(Math.min(state.duration,Math.max(0,...firstImages)),true); if(meta.clock!=='bag_log_time')notice('时间轴使用服务端提供的录制时钟；原始 header 时间见消息检查器。');
      const url=new URL(location.href);url.searchParams.set('session',id);history.replaceState(null,'',url);
    } catch(e) { if(e.name==='AbortError'||generation!==state.generation)return;notice(`读取录制索引失败：${e.message}`,true);$('snapshot-state').textContent='索引不可用'; }
    finally { if(generation===state.generation)state.metaLoading=false; }
  }
  function enableControls(enabled) { for(const id of ['play','step-back','step-forward','seek','jump-time','jump'])$(id).disabled=!enabled; }
  function visibleTopics() { const query=$('topic-search').value.toLowerCase().trim(), group=$('topic-kind').value;return state.topics.filter(t=>(group==='all'||kind(t)===group)&&`${t.topic} ${t.type}`.toLowerCase().includes(query)); }
  function setSelected(id,on) { if(on&&!state.selected.has(id)&&state.selected.size>=24){toast('同时回放最多 24 个话题；请先取消部分话题。');return false;}if(on)state.selected.add(id);else state.selected.delete(id);if(state.inspector===id&&!on)state.inspector=[...state.selected][0]||null;renderTopics();renderCameras();renderInspector();scheduleSeek(state.desired,true);return true; }
  function focusTopic(id) { if(!state.selected.has(id)&&!setSelected(id,true))return;state.inspector=id;renderTopics();renderInspector();renderSampleTable(); }
  function renderTopics() {
    $('topic-count').textContent=state.topics.length;$('selected-count').textContent=`${state.selected.size} 已选`;$('topics').replaceChildren();const rows=visibleTopics();
    if(!rows.length){$('topics').append(node('p','empty',state.meta?'没有匹配的话题':'先选择已就绪的录制'));return;}
    for(const t of rows){const row=node('div',`topic-row${state.inspector===t.id?' active':''}`);const check=node('input');check.type='checkbox';check.checked=state.selected.has(t.id);check.setAttribute('aria-label',`同步回放 ${t.topic}`);check.addEventListener('change',()=>{if(!setSelected(t.id,check.checked))check.checked=false;});const name=node('button','topic-name',t.topic);name.title=t.type||'';name.append(node('small','',`${String(t.type||'未知类型').replace(/\/msg\//,'/')} · ${number(t.message_count,0)} 条`));name.addEventListener('click',()=>focusTopic(t.id));row.append(check,node('i',`kind-dot ${kind(t)}`),name);$('topics').append(row);}
  }
  function renderCameras() {
    cancelImages();
    // Move the original panel, never clone/recreate its canvas or controls:
    // topic changes must preserve map interaction listeners and DOM identity.
    trajectoryPanel?.remove();
    const grid=$('cameras');grid.replaceChildren();
    const selectedCameras = [...state.selected].map(topicById).filter(t => t && kind(t)==='image');
    const cameras = state.ex002 ? selectedCameras : orderedCameraTopics(state.topics.filter(t=>state.selected.has(t.id)&&kind(t)==='image'));
    grid.classList.remove('single');grid.dataset.count=String(cameras.length);grid.dataset.cells=String(cameras.length+(trajectoryPanel?1:0));
    if(!cameras.length){const empty=node('div','empty camera-empty');empty.append(node('span','empty-symbol','▦'),node('strong','','尚未选择图像话题'),node('span','','在左侧勾选相机或深度话题'));grid.append(empty);}
    for(const t of cameras){const card=node('article','camera-card');card.dataset.topicId=t.id;const side=gripperDisplaySide(t);if(side){card.dataset.gripperPosition=side;card.title='左右显示顺序沿用录制端约定；不代表已确认物理外参';}const visual=node('div','camera-visual');const img=node('img');img.alt=`${t.topic} 当前录制帧`;img.hidden=true;visual.append(img,node('div','camera-overlay','等待当前时刻的图像'));const meta=node('div','camera-meta');meta.append(node('span','camera-stamp','t —'),node('span','camera-age','Age —'));card.append(visual,node('div','camera-name mono',`${t.kind==='depth'?'DEPTH · ':'RGB · '}${t.topic}`),meta);grid.append(card);}
    if(trajectoryPanel){trajectoryPanel.classList.add('trajectory-tile');grid.append(trajectoryPanel);}
    requestAnimationFrame(()=>fitMap());
  }
  function markPending() { $('snapshot-state').textContent='正在定位…';$('snapshot-state').className='pill blue';for(const card of $('cameras').children){const visual=card.querySelector('.camera-visual');if(visual){visual.classList.add('pending');const overlay=visual.querySelector('.camera-overlay');overlay.hidden=false;overlay.textContent='正在读取所选时刻…';}} }
  function updateControls() { $('seek').value=String(state.desired);$('current-time').textContent=clock(state.desired);$('duration-time').textContent=clock(state.duration);if(document.activeElement!==$('jump-time'))$('jump-time').value=state.desired.toFixed(3);$('metric-time').textContent=clock(state.rendered);$('timeline-caption').textContent=!state.meta?'统一时间线 · 等待选择录制':Math.abs(state.desired-state.rendered)>.02?`正在定位 ${clock(state.desired)} · 画面为 ${clock(state.rendered)}`:`统一录制时钟 · ${state.selected.size} 话题同步`; }
  function scheduleSeek(t,immediate=false) {
    state.desired=Math.min(state.duration,Math.max(0,Number(t)||0));state.anchorT=state.desired;state.anchor=performance.now();updateControls();if(!state.meta)return;
    state.controller?.abort();for(const c of state.imageControllers.values())c.abort();state.imageControllers.clear();state.inFlight=false;state.seekVersion++;clearTimeout(state.debounce);markPending();state.debounce=setTimeout(()=>fetchSnapshot(),immediate?0:75);
  }
  const snapshotViewer=Date.now().toString(36)+Math.random().toString(36).slice(2)+Math.random().toString(36).slice(2);
  async function fetchSnapshot() {
    if(!state.meta||state.inFlight)return;clearTimeout(state.debounce);const generation=state.generation,version=++state.seekVersion,requestedT=state.desired;state.controller=new AbortController();state.inFlight=true;state.lastFetch=performance.now();
    if(!state.selected.size){state.samples.clear();state.rendered=requestedT;state.inFlight=false;renderInspector();renderSampleTable();drawMap();updateControls();$('snapshot-state').textContent='未选话题';return;}
    const knownSamples=[...$('cameras').querySelectorAll('img')].filter(img=>!img.hidden&&img.complete&&img.naturalWidth&&img.__pixelSample?.status==='ok').map(img=>img.__pixelSample.sample_id).filter(Number.isSafeInteger);
    const params=new URLSearchParams({known_samples:knownSamples.join(','),t:requestedT.toFixed(9),topics:[...state.selected].join(','),inline_images:'1',viewer:snapshotViewer,seq:String(version)});
    try{const result=await json(`${apiPath('/snapshot')}?${params}`,state.controller.signal);if(generation!==state.generation||version!==state.seekVersion)return;const nextT=finite(result.t)?result.t:requestedT,nextSamples=new Map((result.samples||[]).map(s=>[s.topic_id,s]));const imageErrors=await renderImages(nextSamples,nextT,generation,version,result._node2_images);if(generation!==state.generation||version!==state.seekVersion)return;state.rendered=nextT;state.samples=nextSamples;renderSampleTable();renderInspector();drawMap();updateControls();$('snapshot-state').textContent=`已定位 ${clock(state.rendered)}${imageErrors?` · ${imageErrors} 路画面暂不可用`:''}`;$('snapshot-state').className=imageErrors?'pill warning':'pill ready';}
    catch(e){if(e.name==='AbortError'||generation!==state.generation||version!==state.seekVersion)return;$('snapshot-state').textContent='读取失败';$('snapshot-state').className='pill error';notice(`读取当前时刻失败：${e.message}`,true);pause();for(const overlay of $('cameras').querySelectorAll('.camera-overlay')){overlay.hidden=false;overlay.textContent='此时刻读取失败，请重新定位';}}
    finally{if(generation===state.generation&&version===state.seekVersion)state.inFlight=false;}
  }
  function sampleInfo(sample,topic) {
    if(!sample)return{label:'未请求 / 无数据',cls:'warning',age:null};if(sample.status!=='ok')return{label:labelStatus(sample.status),cls:sample.status==='empty'?'warning':'error',age:sample.age_s};
    const age=finite(sample.age_s)?sample.age_s:finite(sample.t)?Math.max(0,state.rendered-sample.t):null;const stale=finite(age)&&age>Number(topic?.stale_after_s??1);return{label:stale?'历史样本 · 已陈旧':'有数据',cls:stale?'warning':'ready',age};
  }
  function bindPixelPicker(img, topic) {
    if (img.dataset.pixelPickerBound) return;
    img.dataset.pixelPickerBound = '1';
    if (!(topic.kind === 'depth' || /depth/i.test(topic.topic)) || !/head/i.test(topic.topic)) return;
    img.title = '点击头部深度图中的目标，记录原始深度像素；转换时根据标定和位姿计算坐标';
    img.classList.add('pixel-pickable');
    img.addEventListener('click', async event => {
      const sample = img.__pixelSample;
      if (img.hidden || !img.complete || !img.naturalWidth || !img.naturalHeight || !sample || img.closest('.camera-visual')?.classList.contains('pending')) return;
      const width=sample.payload?.width,height=sample.payload?.height;
      if (!finite(sample.t) || !Number.isInteger(width) || !Number.isInteger(height) || width<=0 || height<=0) {
        toast('当前帧缺少原始图像尺寸或时间，不能准确记录像素。请重新定位后再试。',true); return;
      }
      const rect = img.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      // object-fit:contain letterboxes portrait/4:3 previews within 16:9 cards.
      // Only the displayed image content maps to native pixels, never black bars.
      const scale=Math.min(rect.width/img.naturalWidth,rect.height/img.naturalHeight);
      const shownWidth=img.naturalWidth*scale,shownHeight=img.naturalHeight*scale;
      const x=event.clientX-rect.left-(rect.width-shownWidth)/2;
      const y=event.clientY-rect.top-(rect.height-shownHeight)/2;
      if(x<0||y<0||x>=shownWidth||y>=shownHeight) return;
      if(state.playing)pause(true);
      const pickToken=Symbol();img.__depthPickToken=pickToken;
      const px=Math.min(width-1,Math.round(x*width/shownWidth)),py=Math.min(height-1,Math.round(y*height/shownHeight));
      const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),12000);
      let depthValidation;
      try {
        const url=new URL(sample.image_url,window.location.href);url.searchParams.set('depth_x',px);url.searchParams.set('depth_y',py);
        const response=await fetch(url,{cache:'no-store',signal:controller.signal});
        if(!response.ok)throw new Error('深度校验未完成，请稍后重试；本次未保存标注。');
        const checked=await response.json();
        if(img.__pixelSample!==sample||img.__depthPickToken!==pickToken)return;
        if(checked.width!==width||checked.height!==height||String(checked.sample_id)!==String(sample.sample_id)||checked.x!==px||checked.y!==py)throw new Error('深度校验身份不匹配');
        if(!Number.isInteger(checked.depth_mm)||checked.depth_mm<0||checked.depth_mm>65535||checked.valid!==(checked.depth_mm>0))throw new Error('深度校验数据异常');
        // A real object can have a depth hole. Keep its human-selected 2-D
        // location; never move it to a nearby floor pixel to invent a 3-D goal.
        depthValidation={status:checked.valid?'valid':'missing',depth_mm:checked.depth_mm,method:'exact_source_pixel'};
      } catch(error) {toast('深度校验未完成，请稍后重试；本次未保存标注。',true);return;}
      finally {clearTimeout(timeout);}
      document.dispatchEvent(new CustomEvent('vln:pixel-pick', {detail: {
        camera: topic.topic, t: sample.t,
        x: px, y: py, depth_validation:depthValidation,
        width, height, sample_id:sample.sample_id,
        bag_timestamp_ns:sample.bag_timestamp_ns, header_timestamp_ns:sample.header_timestamp_ns,
        frame_id:sample.frame_id, coordinate_space:'native_depth_pixels',
        kind: topic.kind,
        // The replay service may attach a calibrated 3-D point to the
        // snapshot in an extended payload. Keep this event forward-compatible
        // without inventing a coordinate when it is not available.
        world: depthValidation.status==='valid'?(sample.world || sample.world_point || sample.payload?.world || null):null
      }}));
    });
  }
  async function renderImages(samples,nextT,generation,version,inlineImages={}) {
    for(const c of state.imageControllers.values())c.abort();state.imageControllers.clear();const queued=[],staged=[];
    for(const card of $('cameras').children){const id=card.dataset.topicId;if(!id)continue;const t=topicById(id),sample=samples.get(id),info=sampleInfo(sample,t),visual=card.querySelector('.camera-visual'),img=visual.querySelector('img'),overlay=visual.querySelector('.camera-overlay');
      bindPixelPicker(img, t); const update={card,visual,img,overlay,sample,info,url:null,error:null};staged.push(update);const url=sample?.status==='ok'?safeUrl(sample.image_url):null;
      if(!state.playing){visual.classList.add('pending');overlay.hidden=false;overlay.textContent=img.hidden?`正在读取 ${clock(nextT)}…`:`正在读取 ${clock(nextT)}，保留上一帧…`;}
      if(!url){update.error=sample?.status==='ok'?'该图像暂未生成预览':info.label;continue;}
      if(!img.hidden&&img.complete&&img.naturalWidth&&img.__pixelSample?.image_url===sample.image_url&&img.dataset.objectUrl){update.url=img.dataset.objectUrl;update.reused=true;continue;}
      const c=new AbortController();state.imageControllers.set(id,c);
      queued.push(async()=>{try{let blob;const encoded=inlineImages?.[sample.image_url];if(typeof encoded==='string'&&encoded.length<=12*1024*1024){const raw=atob(encoded),bytes=new Uint8Array(raw.length);for(let i=0;i<raw.length;i++)bytes[i]=raw.charCodeAt(i);if(bytes[0]!==255||bytes[1]!==216)throw new Error('Invalid preview image');blob=new Blob([bytes],{type:'image/jpeg'});}else{const r=await readOnlyFetch(url,{signal:c.signal,cache:'force-cache',onRetry:attempt=>{if(generation!==state.generation||version!==state.seekVersion||c.signal.aborted)return;visual.classList.add('pending');overlay.hidden=false;overlay.textContent=`服务器繁忙，正在等待图像重试（${attempt}/3）…`;$('snapshot-state').textContent='正在等待服务器释放图像读取资源…';}});if(!r.ok)throw new Error([429,503].includes(r.status)?`服务器繁忙（HTTP ${r.status}），本轮重试已用完；拖动进度条可重试`:`HTTP ${r.status}`);blob=await r.blob();}if(c.signal.aborted||generation!==state.generation||version!==state.seekVersion)return;const local=URL.createObjectURL(blob);state.objectUrls.add(local);update.url=local;const candidate=new Image();candidate.src=local;await candidate.decode();}catch(e){update.error=e.name==='AbortError'?'已取消':`图像不可用：${e.message}`;}});
    }
    // Two decodes at most per snapshot; leave room for trajectory/API reads.
    // Queued work checks the generation before starting, so rapid scrubbing
    // does not keep requesting images for an abandoned cursor/session.
    let next=0;
    const worker=async()=>{while(next<queued.length){if(generation!==state.generation||version!==state.seekVersion)return;await queued[next++]();}};
    await Promise.allSettled(Array.from({length:Math.min(2,queued.length)},worker));
    if(generation!==state.generation||version!==state.seekVersion){for(const u of staged)if(u.url&&!u.reused){URL.revokeObjectURL(u.url);state.objectUrls.delete(u.url);}return;}
    for(const u of staged){const old=u.img.dataset.objectUrl;if(old&&!u.reused){URL.revokeObjectURL(old);state.objectUrls.delete(old);delete u.img.dataset.objectUrl;}u.visual.classList.remove('pending');if(u.url&&!u.error){u.img.src=u.url;u.img.dataset.objectUrl=u.url;u.img.__pixelSample=u.sample;u.img.hidden=false;u.overlay.hidden=true;}else{if(u.url){URL.revokeObjectURL(u.url);state.objectUrls.delete(u.url);}u.img.__pixelSample=null;u.img.hidden=true;u.img.removeAttribute('src');u.overlay.hidden=false;u.overlay.textContent=u.error||'无图像';}u.card.querySelector('.camera-stamp').textContent=`t ${finite(u.sample?.t)?u.sample.t.toFixed(3):'—'} s`;u.card.querySelector('.camera-age').textContent=`Age ${finite(u.info.age)?u.info.age.toFixed(3):'—'} s${u.info.cls==='warning'?' · 陈旧/缺失':''}`;}
    return staged.filter(u=>u.error).length;
  }
  function renderSampleTable(){const body=$('sample-rows');body.replaceChildren();if(!state.selected.size){const tr=node('tr');const td=node('td','empty','未选择话题');td.colSpan=4;tr.append(td);body.append(tr);return;}for(const id of state.selected){const topic=topicById(id);if(!topic)continue;const sample=state.samples.get(id),info=sampleInfo(sample,topic),tr=node('tr',state.inspector===id?'active':'');tr.dataset.topicId=id;tr.tabIndex=0;tr.addEventListener('click',()=>focusTopic(id));tr.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();focusTopic(id);}});tr.append(node('td','mono',topic.topic),node('td','mono',finite(sample?.t)?sample.t.toFixed(3):'—'),node('td','mono',finite(info.age)?info.age.toFixed(3):'—'));const td=node('td');td.append(pill(info.label,info.cls));tr.append(td);body.append(tr);}}
  function scalar(value){if(value===null)return'null';if(value===undefined)return'—';return typeof value==='string'?value:String(value);}
  function fieldTree(value,key,depth=0,budget={count:0}){if(++budget.count>450)return node('div','field-meta','… 字段较多，请查看 JSON 或下载原始消息');if(depth>8)return node('div','field-meta',`${key}: 层级过深，展开已截断`);if(value!==null&&typeof value==='object'){const d=node('details');d.open=depth<2;const entries=Object.entries(value),summary=node('summary','',`${key} ${Array.isArray(value)?`[${entries.length}]`:`{${entries.length}}`}`);d.append(summary);for(const[k,v]of entries.slice(0,120)){d.append(fieldTree(v,k,depth+1,budget));if(budget.count>450)break;}if(entries.length>120)d.append(node('div','field-meta',`另有 ${entries.length-120} 项，未在树中展开`));return d;}const line=node('div','field-line');line.append(node('span','field-key',key),node('span','field-value',scalar(value)));return line;}
  function renderInspector(){const topic=topicById(state.inspector);const sample=state.samples.get(state.inspector);$('inspector-topic').textContent=topic?.topic||'未选择话题';$('inspector-type').textContent=topic?.type||'';$('copy-message').disabled=!sample||sample.payload===undefined;$('field-tree').replaceChildren();$('message-json').textContent='';$('joint-chart-wrap').hidden=true;$('sample-warning').hidden=true;if(!topic){$('inspector-meta').textContent='点击左侧话题名称或快照行';$('field-tree').append(node('p','empty','此处显示实际录制字段'));return;}const info=sampleInfo(sample,topic);$('inspector-meta').textContent=sample?`样本 t ${finite(sample.t)?sample.t.toFixed(3):'—'} s · Age ${finite(info.age)?info.age.toFixed(3):'—'} s · ${sample.frame_id||'未提供坐标系'}\nbag ns: ${sample.bag_timestamp_ns||'—'}\nheader ns: ${sample.header_timestamp_ns||'—'}`:'等待当前时刻消息';if(!sample||sample.status!=='ok'){$('field-tree').append(node('p','empty',sample?.error||info.label));return;}const payload=sample.payload??{};$('field-tree').append(fieldTree(payload,'message'));$('message-json').textContent=JSON.stringify(payload,null,2);if(info.cls==='warning'){$('sample-warning').hidden=false;$('sample-warning').textContent='此消息早于当前游标超过 1 秒。展示的是历史样本，不代表传感器此刻仍在发布；静态 TF / 标定也可能正常长期不更新。';}if(sample.truncated||sample.payload_truncated){$('sample-warning').hidden=false;$('sample-warning').textContent='消息过大，接口返回了有界字段预览。完整数组 / 二进制数据请查原始 MCAP。';}if(kind(topic)==='joint')renderJoints(payload);}
  function renderJoints(payload){const names=Array.isArray(payload.name)?payload.name:Array.isArray(payload.joint_names)?payload.joint_names:[];let positions=payload.position??payload.positions??payload.actual?.positions;if(!Array.isArray(positions))positions=finite(positions)?[positions]:[];const pairs=positions.slice(0,32).map((v,i)=>({name:names[i]||`position[${i}]`,value:v})).filter(p=>finite(p.value));for(const key of ['width','opening','effort','force','target_position'])if(finite(payload[key]))pairs.push({name:key,value:payload[key]});if(!pairs.length)return;$('joint-chart-wrap').hidden=false;$('joint-values').replaceChildren();const extent=Math.max(...pairs.map(p=>Math.abs(p.value)),1e-9);for(const p of pairs){const row=node('div','joint-row');row.append(node('span','joint-label mono',p.name),node('span','joint-number',p.value.toFixed(4)));const bar=node('span','joint-bar'),fill=node('i');fill.style.width=`${Math.min(100,Math.abs(p.value)/extent*100)}%`;bar.append(fill);row.append(bar);$('joint-values').append(row);}}
  function renderDownloads(files){$('downloads').replaceChildren();for(const file of files){const url=safeUrl(file.url||file.download_url);if(!url)continue;const a=node('a','',`${file.name||file.path||'下载数据'}${finite(file.size_bytes)?` · ${bytes(file.size_bytes)}`:''}`);a.href=url;a.download=String(file.name||'');$('downloads').append(a);}}
  function setupTrajectoryTopics(){const poses=state.topics.filter(t=>['pose','path'].includes(t.kind)&&Number(t.message_count)>0).sort((a,b)=>posePriority(a)-posePriority(b));$('trajectory-topic').replaceChildren();for(const t of poses){const o=node('option','',t.topic);o.value=t.id;$('trajectory-topic').append(o);}if(!poses.length){const o=node('option','','无可绘制位姿 / 路径话题');o.value='';$('trajectory-topic').append(o);drawMap();return;}loadTrajectory();}
  // Read-only async trajectory jobs may still be calculating after a response.
  // Poll the SAME job instead of asking the reviewer to resubmit; never retry writes.
  async function waitTrajectoryRead(read, url, {signal, onPending, budgetMs=180000}={}) {
    const controller=new AbortController(), started=Date.now();
    const cancel=()=>controller.abort();
    if(signal?.aborted)controller.abort();
    signal?.addEventListener('abort',cancel,{once:true});
    const timer=setTimeout(cancel,budgetMs);
    try {
      while(!controller.signal.aborted) {
        let result;
        try { result=await read(url,{signal:controller.signal}); }
        catch(error) {
          if(![429,503].includes(error.status))throw error;
          result={status:'pending',reason:'服务器正在处理其他读取任务'};
        }
        if(controller.signal.aborted)throw new DOMException('Read cancelled','AbortError');
        if(result.status!=='pending')return result;
        onPending?.(result,Math.round((Date.now()-started)/1000));
        const remaining=budgetMs-(Date.now()-started);
        if(remaining<=0)break;
        const delay=Math.min(remaining,Math.max(500,Math.min(3000,(Number(result.retry_after_s)||1.5)*1000)));
        await new Promise((resolve,reject)=>{
          let timeout;
          const abort=()=>{clearTimeout(timeout);controller.signal.removeEventListener('abort',abort);reject(new DOMException('Read cancelled','AbortError'));};
          if(controller.signal.aborted){abort();return;}
          timeout=setTimeout(()=>{controller.signal.removeEventListener('abort',abort);resolve();},delay);
          controller.signal.addEventListener('abort',abort,{once:true});
        });
      }
      throw new DOMException('Read cancelled','AbortError');
    } catch(error) {
      if(controller.signal.aborted&&!signal?.aborted)throw new Error('轨迹仍在后台计算，已等待 3 分钟；稍后重新打开可读取已有结果。');
      throw error;
    } finally {
      clearTimeout(timer);signal?.removeEventListener('abort',cancel);
    }
  }
  async function loadTrajectory(){const id=$('trajectory-topic').value;state.trajectoryController?.abort();const version=++state.trajectoryVersion,generation=state.generation;state.groups=[];state.activeGroup=null;state.view=null;drawMap();renderPauseMarkers('停顿提示 · 读取位姿…');if(!id||!state.meta){renderPauseMarkers();return;}state.trajectoryController=new AbortController();$('trajectory-note').textContent='读取位姿序列…';try{const data=await waitTrajectoryRead((url,options)=>json(url,options.signal),`${apiPath('/trajectory')}?${new URLSearchParams({topic:id,limit:'2000'})}`,{signal:state.trajectoryController.signal,onPending:(_result,seconds)=>{if(version===state.trajectoryVersion&&generation===state.generation)$('trajectory-note').textContent=`轨迹计算中，已等待 ${seconds} 秒；完成后自动显示，可先查看画面。`;}});if(version!==state.trajectoryVersion||generation!==state.generation)return;state.groups=(data.groups||[]).map(g=>({...g,pausePoints:g.points||[],points:(g.points||[]).filter(p=>finite(p.t)&&finite(p.x)&&finite(p.y)).sort((a,b)=>a.t-b.t)}));$('trajectory-frame').replaceChildren();state.groups.forEach((g,i)=>{const o=node('option','',g.frame_id||'未提供 frame');o.value=String(i);$('trajectory-frame').append(o);});$('trajectory-frame').hidden=state.groups.length<2;state.activeGroup=state.groups[0]||null;$('trajectory-note').textContent=data.sampled?'抽样轨迹预览（最多 2000 点）· 不同坐标系独立显示':'真实位姿序列 · 不同坐标系独立显示';fitMap();renderPauseMarkers();}catch(e){if(e.name==='AbortError'||version!==state.trajectoryVersion||generation!==state.generation)return;$('trajectory-note').textContent=`轨迹读取失败：${e.message}`;renderPauseMarkers('停顿提示 · 位姿读取失败');}}
  function mapSize(){const canvas=$('trajectory'),r=canvas.getBoundingClientRect(),dpr=Math.min(2,devicePixelRatio||1);const w=Math.max(1,r.width),h=Math.max(1,r.height);if(canvas.width!==Math.round(w*dpr)||canvas.height!==Math.round(h*dpr)){canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);}const ctx=canvas.getContext('2d');ctx.setTransform(dpr,0,0,dpr,0,0);return{ctx,w,h};}
  function fitMap(){const points=state.activeGroup?.points||[];if(points.length){let x0=Infinity,x1=-Infinity,y0=Infinity,y1=-Infinity;for(const p of points){x0=Math.min(x0,p.x);x1=Math.max(x1,p.x);y0=Math.min(y0,p.y);y1=Math.max(y1,p.y);}const {w,h}=mapSize();state.view={cx:(x0+x1)/2,cy:(y0+y1)/2,scale:Math.max(.01,Math.min((w-80)/Math.max(x1-x0,1),(h-95)/Math.max(y1-y0,1)))};}drawMap();}
  const currentIndex=(points,t)=>{let lo=0,hi=points.length;while(lo<hi){const mid=(lo+hi)>>1;if(points[mid].t<=t)lo=mid+1;else hi=mid;}return lo-1;};
  function currentPose(){const id=$('trajectory-topic').value,s=state.samples.get(id);if(topicById(id)?.kind!=='pose'||s?.status!=='ok'||!finite(s.t)||s.t>state.rendered)return null;const frame=s.frame_id||s.payload?.header?.frame_id||'';if(frame!==(state.activeGroup?.frame_id||''))return null;const p=s.payload?.pose?.pose||s.payload?.pose,position=p?.position;if(!finite(position?.x)||!finite(position?.y))return null;const q=p.orientation;let yaw=null;if(q&&['x','y','z','w'].every(k=>finite(q[k]))){const norm=Math.hypot(q.x,q.y,q.z,q.w);if(norm>0){const x=q.x/norm,y=q.y/norm,z=q.z/norm,w=q.w/norm;yaw=Math.atan2(2*(w*z+x*y),1-2*(y*y+z*z));}}return{t:s.t,x:position.x,y:position.y,z:position.z,yaw,exact:true};}
  function drawMap(){const {ctx,w,h}=mapSize();ctx.clearRect(0,0,w,h);ctx.fillStyle='#f7fafc';ctx.fillRect(0,0,w,h);const points=state.activeGroup?.points||[],v=state.view||{cx:0,cy:0,scale:35};const project=p=>({x:w/2+(p.x-v.cx)*v.scale,y:h/2-(p.y-v.cy)*v.scale});const tick=Math.pow(10,Math.floor(Math.log10(60/v.scale))),spacing=tick*v.scale;ctx.strokeStyle='#e4ecf2';ctx.lineWidth=1;ctx.beginPath();for(let x=((w/2-v.cx*v.scale)%spacing+spacing)%spacing;x<w;x+=spacing){ctx.moveTo(x,0);ctx.lineTo(x,h);}for(let y=((h/2+v.cy*v.scale)%spacing+spacing)%spacing;y<h;y+=spacing){ctx.moveTo(0,y);ctx.lineTo(w,y);}ctx.stroke();$('map-empty').hidden=points.length>0;$('frame-label').textContent=`FRAME ${state.activeGroup?.frame_id||'—'} · XY / m`;$('pose-label').textContent='无当前位姿';if(!points.length)return;
    const index=currentIndex(points,state.rendered);function line(start,end,color,width,dash){if(end<start)return;ctx.beginPath();ctx.strokeStyle=color;ctx.lineWidth=width;ctx.setLineDash(dash);for(let i=start;i<=end;i++){const p=project(points[i]);if(i===start)ctx.moveTo(p.x,p.y);else ctx.lineTo(p.x,p.y);}ctx.stroke();ctx.setLineDash([]);}line(Math.max(0,index),points.length-1,'#bdcbd6',2,[4,4]);line(0,index,'#1769aa',2.5,[]);
    const origin=project(points[0]);ctx.fillStyle='#fff';ctx.strokeStyle='#38a17e';ctx.lineWidth=2;ctx.beginPath();ctx.arc(origin.x,origin.y,4,0,Math.PI*2);ctx.fill();ctx.stroke();const pose=currentPose()||(index>=0?points[index]:null);if(pose){const p=project(pose);if(pose.exact&&index>=0){const previous=project(points[index]);ctx.strokeStyle='#1769aa';ctx.lineWidth=2.5;ctx.beginPath();ctx.moveTo(previous.x,previous.y);ctx.lineTo(p.x,p.y);ctx.stroke();}ctx.save();ctx.translate(p.x,p.y);if(finite(pose.yaw)){ctx.rotate(-pose.yaw);ctx.beginPath();ctx.moveTo(11,0);ctx.lineTo(-7,-6);ctx.lineTo(-4,0);ctx.lineTo(-7,6);ctx.closePath();}else{ctx.beginPath();ctx.arc(0,0,6,0,Math.PI*2);}ctx.fillStyle='#d49a2f';ctx.strokeStyle='#fff';ctx.lineWidth=2;ctx.fill();ctx.stroke();ctx.restore();$('pose-label').textContent=`x ${pose.x.toFixed(2)} · y ${pose.y.toFixed(2)} · t ${pose.t.toFixed(3)} s${state.rendered-pose.t>1?' · 陈旧':''}${pose.exact?'':' · 抽样点'}`;}
    ctx.fillStyle='#8b9fab';ctx.font='9px Consolas';ctx.fillText(`${number(tick,3)} m / 格`,12,h-31);
  }
  function pause(reconcile=false){state.playing=false;cancelAnimationFrame(state.raf);$('play').textContent='▶';$('play').setAttribute('aria-label','播放');if(reconcile&&state.meta)scheduleSeek(state.desired,true);}
  function play(){if(!state.meta)return;if(state.desired>=state.duration)scheduleSeek(0,true);state.playing=true;state.anchor=performance.now();state.anchorT=state.desired;$('play').textContent='Ⅱ';$('play').setAttribute('aria-label','暂停');state.raf=requestAnimationFrame(tick);}
  function tick(now){if(!state.playing)return;state.desired=Math.min(state.duration,state.anchorT+(now-state.anchor)/1000*Number($('speed').value));updateControls();if(!state.inFlight&&now-state.lastFetch>140)fetchSnapshot();if(state.desired>=state.duration){pause();if(!state.inFlight)fetchSnapshot();else{const g=state.generation;setTimeout(()=>{if(g===state.generation&&!state.playing)scheduleSeek(state.duration,true);},250);}return;}state.raf=requestAnimationFrame(tick);}
  async function step(direction){if(!state.meta)return;pause();const topic=state.inspector||[...state.selected][0];if(!topic){toast('请先选择逐帧对应的话题');return;}const generation=state.generation,version=state.seekVersion;try{const data=await json(`${apiPath('/step')}?${new URLSearchParams({topic,t:state.desired.toFixed(9),direction})}`);if(generation!==state.generation||version!==state.seekVersion)return;if(finite(data.t))scheduleSeek(data.t,true);else toast(direction==='prev'?'已到该话题第一条消息':'已到该话题最后一条消息');}catch(e){if(generation===state.generation&&version===state.seekVersion)toast(`逐帧定位失败：${e.message}`,true);}}
  $('refresh').addEventListener('click',refreshSessions);$('session-search').addEventListener('input',renderSessions);$('topic-search').addEventListener('input',renderTopics);$('topic-kind').addEventListener('change',renderTopics);
  $('clear-topics').addEventListener('click',()=>{state.selected.clear();state.inspector=null;renderTopics();renderCameras();scheduleSeek(state.desired,true);});$('select-visible').addEventListener('click',()=>{const rows=visibleTopics();for(const t of rows){if(state.selected.size>=24)break;state.selected.add(t.id);}if(rows.some(t=>!state.selected.has(t.id)))toast('已加入前 24 个话题；为保证响应速度，请分组检查。');if(!state.inspector)state.inspector=[...state.selected][0]||null;renderTopics();renderCameras();scheduleSeek(state.desired,true);});
  $('play').addEventListener('click',()=>state.playing?pause(true):play());$('seek').addEventListener('input',()=>{pause();scheduleSeek(Number($('seek').value));});$('seek').addEventListener('change',()=>scheduleSeek(Number($('seek').value),true));$('jump').addEventListener('click',()=>{pause();scheduleSeek(Number($('jump-time').value),true);});$('jump-time').addEventListener('keydown',e=>{if(e.key==='Enter')$('jump').click();});$('speed').addEventListener('change',()=>{state.anchorT=state.desired;state.anchor=performance.now();});$('step-back').addEventListener('click',()=>step('prev'));$('step-forward').addEventListener('click',()=>step('next'));
  $('trajectory-topic').addEventListener('change',loadTrajectory);$('trajectory-frame').addEventListener('change',()=>{state.activeGroup=state.groups[Number($('trajectory-frame').value)]||null;fitMap();renderPauseMarkers();});$('fit-map').addEventListener('click',fitMap);
  for(const tab of ['fields','json'])$(`${tab}-tab`).addEventListener('click',()=>{state.tab=tab;for(const name of ['fields','json']){$(`${name}-tab`).classList.toggle('active',name===tab);$(`${name}-tab`).setAttribute('aria-selected',String(name===tab));}$('field-tree').hidden=tab!=='fields';$('message-json').hidden=tab!=='json';});
  $('copy-message').addEventListener('click',async()=>{try{await navigator.clipboard.writeText(JSON.stringify(state.samples.get(state.inspector)?.payload??{},null,2));toast('已复制当前消息 JSON');}catch{toast('浏览器禁止自动复制，请切换 JSON 后手动复制。');}});
  const canvas=$('trajectory');canvas.addEventListener('wheel',e=>{e.preventDefault();if(!state.view)return;const r=canvas.getBoundingClientRect(),px=e.clientX-r.left-r.width/2,py=e.clientY-r.top-r.height/2,v=state.view,wx=v.cx+px/v.scale,wy=v.cy-py/v.scale,newScale=Math.max(.01,Math.min(3000,v.scale*Math.exp(-e.deltaY*.001)));v.cx=wx-px/newScale;v.cy=wy+py/newScale;v.scale=newScale;drawMap();},{passive:false});canvas.addEventListener('pointerdown',e=>{if(!state.view)return;canvas.setPointerCapture(e.pointerId);state.pointer={id:e.pointerId,x:e.clientX,y:e.clientY,cx:state.view.cx,cy:state.view.cy,moved:false};});canvas.addEventListener('pointermove',e=>{const p=state.pointer;if(!p||p.id!==e.pointerId)return;const dx=e.clientX-p.x,dy=e.clientY-p.y;if(Math.hypot(dx,dy)>3)p.moved=true;state.view.cx=p.cx-dx/state.view.scale;state.view.cy=p.cy+dy/state.view.scale;drawMap();});canvas.addEventListener('pointerup',e=>{const p=state.pointer;state.pointer=null;if(!p||p.moved||!state.view)return;const r=canvas.getBoundingClientRect(),v=state.view;let best=null,bestD=18;for(const point of state.activeGroup?.points||[]){const dx=r.width/2+(point.x-v.cx)*v.scale-(e.clientX-r.left),dy=r.height/2-(point.y-v.cy)*v.scale-(e.clientY-r.top),d=Math.hypot(dx,dy);if(d<bestD){best=point;bestD=d;}}if(best){pause();scheduleSeek(best.t,true);}});canvas.addEventListener('pointercancel',()=>state.pointer=null);
  new ResizeObserver(()=>drawMap()).observe(canvas);document.addEventListener('keydown',e=>{const active=document.activeElement;if(e.defaultPrevented||active?.isContentEditable||active?.closest('input,select,textarea,button,summary,a,[role="button"]'))return;if(e.code==='Space'&&state.meta){e.preventDefault();state.playing?pause(true):play();}if(e.key==='ArrowLeft')step('prev');if(e.key==='ArrowRight')step('next');});document.addEventListener('visibilitychange',()=>{if(document.hidden)pause(true);});window.addEventListener('beforeunload',()=>{pause();state.controller?.abort();cancelImages();});
  mountCollectionStats();refreshSessions();setInterval(refreshSessions,8000);
})();
