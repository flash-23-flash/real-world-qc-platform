'use strict';
(() => {
  const $ = id => document.getElementById(id);
  if (!$('idleForm')) return; // An already-open pre-release HTML page can fetch the new script.
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const reasons = {machine:'机器故障',network:'网络波动',battery:'充电 / 换电',setup:'场地 / 任务准备',maintenance:'维护 / 调试',algorithm_test:'算法测试',demo:'展示演示',staffing:'人员安排',break:'人员休息',other:'其他原因'};
  const duration = s => { s=Math.max(0,Math.round(s));return s>=3600 ? `${Math.floor(s/3600)} 小时 ${Math.floor(s%3600/60)} 分` : s>=60 ? `${Math.floor(s/60)} 分 ${s%60} 秒` : `${s} 秒`; };
  const local = ms => new Date(ms+8*3600000).toISOString().slice(0,19);
  const stamp = value => Date.parse(value + (value.length===16 ? ':00' : '') + '+08:00');
  const clock = minute => minute>=1440 ? '24:00' : `${String(Math.floor(minute/60)).padStart(2,'0')}:${String(Math.floor(minute%60)).padStart(2,'0')}`;
  const labelTime = value => String(value).slice(0,19).replace('T',' ');
  const cls = value => value==='pass'?'pass':['fail','error'].includes(value)?'fail':['not_scanned','needs_review'].includes(value)?'pending':'unknown';
  const uuid = () => { const a=crypto.getRandomValues(new Uint8Array(16));a[6]=(a[6]&15)|64;a[8]=(a[8]&63)|128;const s=[...a].map(v=>v.toString(16).padStart(2,'0')).join('');return `${s.slice(0,8)}-${s.slice(8,12)}-${s.slice(12,16)}-${s.slice(16,20)}-${s.slice(20)}`; };
  let episodes=[], selected='', robot='', knownRobots=[], data=null, token='', seq=0, editing=null, saving=false, gaps=[];
  const dayStart = () => Date.parse(`${selected}T00:00:00+08:00`);
  const dailyEpisodes = () => episodes.filter(e => (!robot || e.robot_id===robot) && Date.parse(e.start_at)<dayStart()+86400000 && Date.parse(e.end_at)>dayStart());
  function merged(intervals) {
    const out=[];
    for (const [a,b] of intervals.sort((x,y)=>x[0]-y[0])) {
      if (out.length && a<=out[out.length-1][1]) out[out.length-1][1]=Math.max(b,out[out.length-1][1]);else out.push([a,b]);
    }
    return out;
  }
  function robotOptions() {
    const ids=[...new Set([...knownRobots,...(data?.robots||[])])].filter(Boolean).sort();
    $('timelineRobot').innerHTML='<option value="">全部机器人</option>'+ids.map(r=>`<option value="${esc(r)}">${esc(r)}</option>`).join('');
    if (robot && !ids.includes(robot)) $('timelineRobot').add(new Option(robot,robot));
    $('timelineRobot').value=robot;
    $('idleRobotOptions').innerHTML=ids.map(r=>`<option value="${esc(r)}"></option>`).join('');
  }
  async function loadIdle() {
    if (!selected) return;
    const request=++seq;data=null;token='';$('idleAdd').disabled=true;$('idleExport').disabled=true;
    $('idleStatus').textContent='正在加载空闲记录…';draw();
    try {
      const response=await fetch(`/api/qc/idle?${new URLSearchParams({date:selected,robot_id:robot})}`,{cache:'no-store'});
      if (!response.ok) throw new Error(response.status===404?'请在 43195 真机数据面板登记空闲时段':`加载失败（HTTP ${response.status}），请点击重试`);
      const value=await response.json();if(request!==seq)return;
      data=value;token=value.csrf_token;robotOptions();draw();
      $('idleStatus').textContent='';$('idleAdd').disabled=false;$('idleExport').disabled=!data.records.length;
    } catch(error) {
      if(request!==seq)return;
      $('idleStatus').textContent=error.message+' ';
      const retry=document.createElement('button');retry.textContent='重试';retry.onclick=loadIdle;$('idleStatus').append(retry);
    }
  }
  function draw() {
    if (!selected) return;
    const recordsExpanded=Boolean($('timelineRecords').querySelector('details')?.open);
    const start=dayStart(), end=start+86400000, active=dailyEpisodes(), idle=data?.records||[];
    const ids=[...new Set([...active.map(e=>e.robot_id),...idle.map(e=>e.robot_id)])].sort();
    const clip=e=>[Math.max(0,(Date.parse(e.start_at)-start)/60000),Math.min(1440,(Date.parse(e.end_at)-start)/60000)];
    let activeSeconds=0;gaps=[];
    for(const id of ids) {
      const ranges=merged(active.filter(e=>e.robot_id===id).map(clip));
      activeSeconds+=ranges.reduce((n,[a,b])=>n+(b-a)*60,0);
      if(ranges.length>1) {
        const occupied=merged([...ranges,...idle.filter(e=>e.robot_id===id).map(clip)]);
        const first=ranges[0][0], last=ranges[ranges.length-1][1];let cursor=first;
        for(const [a,b] of occupied) { if(a>cursor && Math.min(a,last)-cursor>=1)gaps.push({robot:id,a:cursor,b:Math.min(a,last)});cursor=Math.max(cursor,b);if(cursor>=last)break; }
      }
    }
    $('timelineSummary').innerHTML=[['录制数',`${active.length} 条`],['录制累计',duration(activeSeconds)],['已登记空闲',data?duration(data.summary.duration_s):'—'],['空闲记录',data?`${idle.length} 条`:'—']].map(([a,b])=>`<div class="timeline-stat"><small>${a}</small><strong>${esc(b)}</strong></div>`).join('');
    const points=[...active,...idle].flatMap(clip);
    const lo=points.length?Math.max(0,Math.floor(Math.min(...points)/60)*60):480;
    const hi=points.length?Math.min(1440,Math.max(lo+60,Math.ceil(Math.max(...points)/60)*60)):1080;
    const span=Math.max(60,hi-lo), tickStep=span>600?120:60;
    const ticks=[];for(let m=lo;m<=hi;m+=tickStep)ticks.push(`<span style="left:${(m-lo)/span*100}%">${clock(m)}</span>`);
    const bar=(entry,isIdle) => {
      const [a,b]=clip(entry),left=(a-lo)/span*100,width=Math.max(.15,(b-a)/span*100);
      const title=`${entry.robot_id} · ${isIdle?entry.reason_label:entry.title||entry.id} · ${clock(a)}–${clock(b)}`;
      return `<button type="button" class="episode-bar ${isIdle?'idle-bar reason-'+entry.reason:cls(entry.qc_status)}" style="left:${left}%;width:${width}%" title="${esc(title)}" aria-label="${esc(title)}" ${isIdle?`data-idle="${esc(entry.id)}"`:''}></button>`;
    };
    $('episodeTimeline').className='episode-timeline collection-timeline';
    $('episodeTimeline').innerHTML=ids.length?`<div class="collection-axis"><div></div><div class="timeline-axis">${ticks.join('')}</div></div>`+ids.map(id=>`<div class="collection-lane"><div class="collection-robot">${esc(id)}<small>录制 / 空闲</small></div><div class="collection-tracks"><div class="collection-track">${active.filter(e=>e.robot_id===id).map(e=>bar(e,false)).join('')}</div><div class="collection-track idle-track">${idle.filter(e=>e.robot_id===id).map(e=>bar(e,true)).join('')}</div></div></div>`).join('')+'<p class="timeline-caption">每台机器人上行为录制、下行为已登记空闲；点击空闲色块可查看和修改。空白不代表故障。</p>':'<p class="timeline-muted">这一天暂无录制或空闲记录，可点击“登记空闲时段”补充。</p>';
    $('timelineRecords').innerHTML=active.length?`<details><summary>查看 ${active.length} 条录制明细</summary><div class="timeline-table-wrap"><table class="timeline-table"><thead><tr><th>机器人</th><th>录制</th><th>开始（北京时间）</th><th>结束</th><th>当天时长</th></tr></thead><tbody>${active.map(e=>`<tr><td>${esc(e.robot_id)}</td><td>${esc(e.title||e.id)}</td><td>${esc(labelTime(e.start_at))}</td><td>${esc(labelTime(e.end_at))}</td><td>${esc(duration((Math.min(end,Date.parse(e.end_at))-Math.max(start,Date.parse(e.start_at)))/1000))}</td></tr>`).join('')}</tbody></table></div></details>`:'';
    $('idleSummary').textContent=data?`${selected} · ${robot||'全部机器人'} · ${duration(data.summary.duration_s)}`:'正在加载';
    if(recordsExpanded && $('timelineRecords').querySelector('details'))$('timelineRecords').querySelector('details').open=true;
    $('idleReasons').innerHTML=data?data.summary.by_reason.filter(r=>r.count).map(r=>`<div class="idle-reason-card reason-${r.reason}"><span>${esc(r.label)}</span><strong>${esc(duration(r.duration_s))}</strong><small>${r.count} 条记录</small></div>`).join(''):'';
    $('idleList').innerHTML=!data?'':idle.length?`<table class="timeline-table"><thead><tr><th>机器人</th><th>起止时间（北京时间）</th><th>当天时长</th><th>原因 / 说明</th><th>填报 / 最近修改</th><th>操作</th></tr></thead><tbody>${idle.map(r=>`<tr><td>${esc(r.robot_id)}</td><td>${esc(labelTime(r.start_at))}<br>${esc(labelTime(r.end_at))}</td><td>${esc(duration(r.visible_duration_s))}</td><td><b>${esc(r.reason_label)}</b><div class="idle-detail">${esc(r.detail||'—')}</div></td><td>${esc(r.created_by)}<small class="idle-updated">${esc(r.updated_by)} · ${esc(labelTime(r.updated_at))}</small></td><td><button type="button" data-idle="${esc(r.id)}">修改 / 删除</button></td></tr>`).join('')}</tbody></table>`:'<p class="timeline-muted">暂无空闲登记。遇到机器故障、网络波动等，可填写实际时段和原因。</p>';
    $('idleGapCount').textContent=`（${gaps.length} 段）`;
    $('idleGaps').innerHTML=gaps.slice(0,100).map((g,i)=>`<button type="button" data-gap="${i}" ${data?'':'disabled'}>${esc(g.robot)} · ${clock(g.a)}–${clock(g.b)} · ${duration((g.b-g.a)*60)}　填写原因</button>`).join('') || '当天暂无可补充的录制间隔。';
  }
  function open(record=null, gap=null) {
    if (!token || saving) return;
    editing=record;const start=dayStart();
    $('idleForm').reset();$('idleForm').dataset.id=record?.id||uuid();
    $('idleDialogTitle').textContent=record?'修改空闲记录':'登记空闲时段';
    $('idleRobot').value=record?.robot_id||gap?.robot||robot||'';
    try{$('idleActor').value=localStorage.getItem('vln-idle-actor')||'';}catch{}
    const fallbackEnd=Math.min(start+9.5*3600000,Date.now());
    $('idleStart').value=record?record.start_at.slice(0,19):local(gap?start+gap.a*60000:fallbackEnd-30*60000);
    $('idleEnd').value=record?record.end_at.slice(0,19):local(gap?start+gap.b*60000:fallbackEnd);
    $('idleReason').value=record?.reason||'';$('idleDetail').value=record?.detail||'';
    $('idleDelete').hidden=!record;$('idleFormError').textContent='';formDuration();
    $('idleDialog').showModal();$('idleRobot').focus();
  }
  function formDuration() {
    const a=stamp($('idleStart').value),b=stamp($('idleEnd').value);
    const overlap=episodes.some(e=>e.robot_id===$('idleRobot').value && Date.parse(e.start_at)<b && Date.parse(e.end_at)>a);
    $('idleDuration').textContent=Number.isFinite(a)&&b>a?`登记时长：${duration((b-a)/1000)}${overlap?'。此时段与已回流录制有重叠，请核对机器编号和时间。':''}`:'';
    $('idleDetail').required=$('idleReason').value==='other';
  }
  async function submit(deleting=false) {
    if(saving)return;
    if(deleting) { if(!$('idleActor').reportValidity())return;if(!confirm('删除这条空闲记录？删除后不再计入统计，修改历史仍会保留。'))return; }
    else if(!$('idleForm').reportValidity())return;
    const body={id:$('idleForm').dataset.id,expected_version:editing?.version||0,actor:$('idleActor').value.trim()};
    if(!deleting)Object.assign(body,{robot_id:$('idleRobot').value.trim(),start_at:$('idleStart').value+'+08:00',end_at:$('idleEnd').value+'+08:00',reason:$('idleReason').value,detail:$('idleDetail').value});
    saving=true;for(const id of ['idleSave','idleDelete','idleCancel','idleClose'])$(id).disabled=true;
    $('idleFormError').textContent='正在保存…';
    try {
      const response=await fetch('/api/qc/idle'+(deleting?'/delete':''),{method:'POST',headers:{'Content-Type':'application/json','X-Annotation-Token':token},body:JSON.stringify(body)});
      const value=await response.json();if(!response.ok)throw new Error(value.error||`HTTP ${response.status}`);
      try{localStorage.setItem('vln-idle-actor',body.actor);}catch{}
      if(!deleting) { selected=value.record.start_at.slice(0,10);$('timelineDate').value=selected;if(robot)robot=value.record.robot_id; }
      $('idleDialog').close();await loadIdle();
      if(data)$('idleStatus').textContent=deleting?'记录已删除。':'空闲记录已保存。';
    }catch(error){$('idleFormError').textContent=error.message;}
    finally{saving=false;for(const id of ['idleSave','idleDelete','idleCancel','idleClose'])$(id).disabled=false;}
  }
  $('idleReason').innerHTML+=[...Object.entries(reasons)].map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('');
  $('idleAdd').onclick=()=>open();$('idleForm').onsubmit=e=>{e.preventDefault();submit();};$('idleDelete').onclick=()=>submit(true);
  for(const id of ['idleCancel','idleClose'])$(id).onclick=()=>{if(!saving)$('idleDialog').close();};
  $('idleDialog').addEventListener('cancel',e=>{if(saving)e.preventDefault();});
  $('idleDialog').addEventListener('close',()=>{if(!saving)loadIdle();});
  for(const id of ['idleStart','idleEnd','idleReason','idleRobot'])$(id).addEventListener('input',formDuration);
  document.addEventListener('click',e=>{const b=e.target.closest('[data-idle],[data-gap]');if(!b)return;if(b.dataset.idle)open(data?.records.find(r=>r.id===b.dataset.idle));else open(null,gaps[Number(b.dataset.gap)]);});
  $('timelineDate').onchange=()=>{if($('timelineDate').value){selected=$('timelineDate').value;loadIdle();}};
  $('timelineRobot').onchange=()=>{robot=$('timelineRobot').value;loadIdle();};
  $('idleExport').onclick=()=>{
    const quote=v=>{let s=String(v??'');if(/^[=+@\-\t\r]/.test(s))s="'"+s;return '"'+s.replaceAll('"','""')+'"';};
    const rows=[['统计日期','机器人','开始时间（北京时间）','结束时间（北京时间）','当天空闲秒数','完整时段秒数','原因','说明','填报人','最近修改人'],...(data?.records||[]).map(r=>[selected,r.robot_id,labelTime(r.start_at),labelTime(r.end_at),r.visible_duration_s,r.duration_s,r.reason_label,r.detail,r.created_by,r.updated_by])];
    const url=URL.createObjectURL(new Blob(['\ufeff'+rows.map(r=>r.map(quote).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}));
    const a=document.createElement('a');a.href=url;a.download=`空闲原因_${selected}.csv`;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  };
  window.CollectionIdle={selectDay(day){
    selected=day;robot='';$('timelineDate').value=selected;robotOptions();loadIdle();
  },render(days,registered=[]){
    episodes=(days||[]).flatMap(d=>d.episodes||[]);knownRobots=[...new Set([...episodes.map(e=>e.robot_id),...registered.map(r=>r.robot_id)])];
    if(saving || $('idleDialog').open)return; // Keep the user's form and its revision token intact during auto-refresh.
    if(!selected)selected=days?.[days.length-1]?.date||local(Date.now()).slice(0,10);
    $('timelineDate').value=selected;robotOptions();loadIdle();
  }};
})();

'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let rows = [];
  function render() {
    const start = $('reviewDayStart').value, end = $('reviewDayEnd').value;
    const person = $('reviewPerson').value, kind = $('reviewTask').value;
    if (start && end && start > end) {
      $('reviewDailyTable').textContent = '开始日期不能晚于结束日期'; return;
    }
    const filtered = rows.filter(r => (!start || r.date >= start) && (!end || r.date <= end) && (!person || r.reviewer === person) && (!kind || r[kind] > 0));
    const cols = kind ? [['date','质检日期'],['reviewer','质检员'],[kind,$('reviewTask').selectedOptions[0].textContent + '（条）']] :
      [['date','质检日期'],['reviewer','质检员'],['records','完成（条）'],['approved','通过'],['rejected','不通过'],['point_nav','点导航'],['pick_trash','捡垃圾'],['take_snacks','拿零食'],['other','其他']];
    const count = filtered.reduce((n, r) => n + r[kind || 'records'], 0);
    $('reviewDailySummary').textContent = `共 ${count} 条 · ${new Set(filtered.map(r => r.reviewer)).size} 位质检员 · ${new Set(filtered.map(r => r.date)).size} 天`;
    $('reviewDailyTable').innerHTML = filtered.length ? `<table><thead><tr>${cols.map(c => `<th>${escape(c[1])}</th>`).join('')}</tr></thead><tbody>${filtered.map(r => `<tr>${cols.map(c => `<td>${escape(r[c[0]])}</td>`).join('')}</tr>`).join('')}</tbody></table>` : '所选条件下暂无已完成质检';
  }
  window.renderReviewerDaily = data => {
    if (!$('reviewDailyTable')) return;
    rows = data?.rows || [];
    const previous = $('reviewPerson').value;
    $('reviewPerson').innerHTML = '<option value="">全部质检员</option>' + [...new Set(rows.map(r => r.reviewer))].sort().map(name => `<option value="${escape(name)}">${escape(name)}</option>`).join('');
    $('reviewPerson').value = [...new Set(rows.map(r => r.reviewer))].includes(previous) ? previous : '';
    $('reviewDailyNote').textContent = data?.description || '按北京时间的实际质检完成日期统计。';
    if (data?.missing_timestamp_records) $('reviewDailyNote').textContent += ` ${data.missing_timestamp_records} 条历史记录缺少明确时间，未归入日期。`;
    render();
  };
  for (const id of ['reviewDayStart','reviewDayEnd','reviewPerson','reviewTask']) $(id)?.addEventListener('change', render);
})();

;
'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmt = value => new Intl.NumberFormat('zh-CN').format(Number(value || 0));
  const fmtHours = value => `${Number(value || 0).toFixed(2)} 小时`;
  const fmtRobotHours = value => fmtHours(Number(value || 0) / 3600);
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
  let allRecords = [];
  const reviewText = value => ({approved:'已确认', rejected:'质检不通过', draft:'待确认'}[value] || '待确认');
  const conversionText = value => ({succeeded:'转换完成', failed:'转换失败', running:'转换中', queued:'排队中', blocked:'未满足转换条件', stale:'已失效', not_queued:'未排队'}[value] || value);
  const qcUrl = id => new URL(`?session=${encodeURIComponent(id)}`, document.querySelector('.qc-link').href).href;

  let loading=false, queuedLoad=false, refreshTimer=0;
  const refreshMs=30000;
  const beijingNow=()=>new Date().toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});
  const filtersKey=()=>['start','end','efficiencyStart','efficiencyEnd'].map(id=>$(id)?.value||'').join('|');
  function liveState(message, failed=false) {
    const node=$('efficiencyLive');if(!node)return;
    node.textContent=message;node.classList.toggle('is-error',failed);
  }
  function scheduleRefresh(delay=refreshMs) {
    clearTimeout(refreshTimer);
    refreshTimer=setTimeout(()=>{if(document.hidden)scheduleRefresh();else load(true);},delay);
  }
  async function load(automatic=false) {
    if(loading){if(!automatic)queuedLoad=true;return;}
    if ($('start').value && $('end').value && $('start').value > $('end').value) {
      $('state').textContent = '录制开始日期不能晚于结束日期'; scheduleRefresh();return;
    }
    if ($('efficiencyStart')?.value && $('efficiencyEnd')?.value && $('efficiencyStart').value > $('efficiencyEnd').value) {
      liveState('统计开始日期不能晚于结束日期',true);scheduleRefresh();return;
    }
    const params = new URLSearchParams();
    if ($('start').value) params.set('start', $('start').value);
    if ($('end').value) params.set('end', $('end').value);
    if ($('efficiencyStart')?.value) params.set('efficiency_start', $('efficiencyStart').value);
    if ($('efficiencyEnd')?.value) params.set('efficiency_end', $('efficiencyEnd').value);
    let nextRefresh=refreshMs;
    const key=filtersKey(),controller=new AbortController();
    const timeout=setTimeout(()=>controller.abort(),25000);
    loading=true;clearTimeout(refreshTimer);
    if(!automatic)$('state').textContent = '正在加载…';
    liveState('正在同步…');
    try {
      const response = await fetch(`/api/qc/analytics?${params}`, {cache:'no-store',signal:controller.signal});
      if(response.status===202){
        nextRefresh=3000;
        $('state').textContent='正在生成所选日期的统计，完成后会自动显示';
        liveState('等待后台统计…');return;
      }
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const result=await response.json();
      if(key!==filtersKey()){queuedLoad=true;return;}
      render(result);
      const stamp=result.updated_at||result.generated_at;
      const generated=stamp&&Number.isFinite(Date.parse(stamp))?new Date(stamp).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):null;
      $('state').textContent = generated?`数据更新于 ${generated}（北京时间） · 每 30 秒自动同步`:`最近同步 ${beijingNow()}（北京时间） · 每 30 秒自动同步`;
      liveState(result.daily_efficiency ? '自动同步中 · 每 30 秒' : '每日统计暂不可用',!result.daily_efficiency);
    } catch (error) {
      const message=error.name==='AbortError'?'请求超时':error.message;
      $('state').textContent = `同步失败：${message}；保留上次结果，稍后自动重试`;
      liveState('同步失败 · 将自动重试',true);
    } finally {
      clearTimeout(timeout);loading=false;
      if(queuedLoad){queuedLoad=false;load(false);}else scheduleRefresh(nextRefresh);
    }
  }


  function renderShijiazhuang(value) {
    if (!$('shijiazhuangDaily')) return;
    if (!value) { $('shijiazhuangSync').textContent='石家庄统计暂不可用，稍后自动重试。'; return; }
    const sum=value.summary||{}, sync=value.sync||{};
    const updated=sync.updated_at?new Date(sync.updated_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'}):'尚未完成首轮同步';
    $('shijiazhuangSync').textContent=`全部日期：来源 ${value.source_total_all_dates ?? '—'} 条 · 已接入 ${value.available_all_dates ?? 0} 条 · 最近同步 ${updated}${sync.stale?' · 同步状态较旧，请核查后台':''}${sync.failed?' · '+sync.failed+' 条导入待重试':''}`;
    $('shijiazhuangSummary').innerHTML=[['筛选范围录制',sum.records||0],['待人工确认',sum.pending||0],['人工通过',sum.approved||0],['人工不通过',sum.rejected||0],['转换完成',sum.converted||0]].map(([label,count])=>`<div class="card"><small>${esc(label)}</small><strong>${fmt(count)}</strong></div>`).join('');
    const rows=value.daily||[];
    $('shijiazhuangDaily').innerHTML=rows.length?`<table class="timeline-table"><thead><tr><th>采集日期</th><th>条数</th><th>时长</th><th>待人工确认</th><th>人工通过</th><th>人工不通过</th><th>转换完成</th></tr></thead><tbody>${rows.map(r=>`<tr><td>${esc(r.date)}</td><td>${fmt(r.records)}</td><td>${esc(fmtDuration(r.duration_s))}</td><td>${fmt(r.pending)}</td><td>${fmt(r.approved)}</td><td>${fmt(r.rejected)}</td><td>${fmt(r.converted)}</td></tr>`).join('')}</tbody></table>`:'<p class="section-note">当前日期范围暂无已接入录制。</p>';
    $('shijiazhuangBatches').innerHTML=`<table class="timeline-table"><thead><tr><th>来源批次（全部日期）</th><th>条数</th></tr></thead><tbody>${(value.batches||[]).map(b=>`<tr><td>${esc(b.name)}</td><td>${fmt(b.records)}</td></tr>`).join('')}</tbody></table>`;
  }

  const legacyEx001Ids = new Set(['0088', '381', '431', '613', '92', 'XREX21ZD2605060320']);
  let registeredModels = new Map();

  function modelFor(robotId) {
    const id = String(robotId || '').trim().toUpperCase();
    const registered = registeredModels.get(id);
    if (registered) return ['EX001', 'EX002'].includes(registered) ? registered : '未识别机型';
    if (legacyEx001Ids.has(id)) return 'EX001';
    return /^(EX00[12])(?:_|$)/.exec(id)?.[1] || '未识别机型';
  }

  function renderModelStats(records, registry) {
    registeredModels = new Map(registry.map(r => [String(r.robot_id).trim().toUpperCase(), String(r.model || '').trim().toUpperCase()]));
    const empty = () => ({records:0, seconds:0, approved:0, rejected:0, pending:0, converted:0});
    const totals = new Map([['EX001', empty()], ['EX002', empty()]]);
    const daily = new Map();
    for (const record of records) {
      const model = modelFor(record.robot_id);
      const date = record.recorded_date || '未知日期';
      if (!totals.has(model)) totals.set(model, empty());
      if (!daily.has(date)) daily.set(date, new Map());
      const day = daily.get(date);
      if (!day.has(model)) day.set(model, empty());
      const review = ['approved','rejected'].includes(record.annotation_status) ? record.annotation_status : 'pending';
      for (const group of [totals.get(model), day.get(model)]) {
        group.records++;
        group.seconds += Number(record.duration_s) || 0;
        group[review]++;
        if (record.conversion_status === 'succeeded') group.converted++;
      }
    }
    function row(model, group, date) {
      return `<tr>${date ? `<td>${esc(date)}</td>` : ''}<th scope="row">${esc(model)}</th><td>${fmt(group.records)}</td><td>${fmtRobotHours(group.seconds)}</td><td>${fmt(group.approved)}</td><td>${fmt(group.rejected)}</td><td>${fmt(group.pending)}</td><td>${fmt(group.converted)}</td></tr>`;
    }
    function table(rows, byDate) {
      const headers = [...(byDate ? ['录制日期'] : []), '机型','回流录制','录制时长','人工已确认','质检不通过','待人工确认','转换完成'];
      return `<table><thead><tr>${headers.map(h => `<th scope="col">${h}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table>`;
    }
    $('modelTotals').innerHTML = table(Array.from(totals, ([model, group]) => row(model, group)), false);
    const rows = [];
    for (const date of Array.from(daily.keys()).sort().reverse()) {
      for (const model of totals.keys()) rows.push(row(model, daily.get(date).get(model) || empty(), date));
    }
    $('modelDaily').innerHTML = rows.length ? table(rows, true) : '当前日期范围暂无录制';
  }

  function render(data) {
    renderModelStats(data.records || [], data.registered_robots || []);
    renderShijiazhuang((data.collection_regions || []).find(r => r.id === "shijiazhuang"));
    renderEfficiency(data.daily_efficiency);
    renderNavigationConversion(data.navigation_conversion);
    window.renderReviewerDaily(data.reviewer_daily);
    renderPointnav(data);
    const s = data.summary || {};
    const review = data.human_review || {};
    const cards = [['回流记录',fmt(s.records),'条录制'],['原始数据量',fmtBytes(s.bytes),'累计接收'],['录制时长',fmtHours(s.hours),'原始录制时长'],['已标注',fmt(s.annotated),'条 · 含草稿'],['人工已确认',fmt(review.approved),'条'],['质检不通过',fmt(review.rejected),'条 · 无效数据'],['待人工确认',fmt(review.pending),'条'],['转换完成',fmt(s.converted),'条录制']];
    $('cards').innerHTML = cards.map(([label,value,sub]) => `<div class="card"><small>${esc(label)}</small><strong>${esc(value)}</strong><div class="sub">${esc(sub)}</div></div>`).join('');
    renderBars('review', [{label:'已确认',count:review.approved},{label:'质检不通过',count:review.rejected},{label:'待人工确认',count:review.pending}]);
    const robotRows = [...(data.robots || [])];
    for (const registered of (data.registered_robots || [])) {
      if (!robotRows.some(row => row.label === registered.robot_id)) robotRows.push({label:registered.robot_id,records:0,duration_s:0});
    }
    renderBars('robots', robotRows.map(r => ({label:r.label,count:r.records,duration_s:r.duration_s})), item => `${fmt(item.count)} 条 · ${fmtRobotHours(item.duration_s)}`);
    const tags = data.tag_statistics || {segments:0,fields:[]};
    $('tagSummary').textContent = `${fmt(tags.segments)} 个任务段 · 含草稿及无效记录`;
    $('tagCards').innerHTML = tags.fields.map((f,i) => `<article class="panel tag-card"><h2>${esc(f.label)}</h2><div class="coverage"><span>已填写 ${fmt(f.filled)} / ${fmt(tags.segments)}</span><b>${tags.segments ? Math.round(f.filled / tags.segments * 100) : 0}%</b></div><div class="coverage-track"><i style="width:${tags.segments ? f.filled / tags.segments * 100 : 0}%"></i></div><div id="tag-${i}" class="bars"></div><small class="tag-missing">未填写 ${fmt(f.missing)} 个任务段</small></article>`).join('');
    tags.fields.forEach((f,i) => renderBars(`tag-${i}`, f.values));
    renderBars('quality', Object.entries(data.quality || {}).map(([label,count]) => ({label:{normal:'正常',flawed:'瑕疵',error:'错误',pending:'待质检',unknown:'未填写'}[label] || label,count})));
    renderBars('tasks', data.task_types || []);
    renderBars('failures', data.failure_reasons || []);
    renderBars('categories', data.categories || []);
    const daily = data.daily || [];
    $('daily').classList.toggle('empty', !daily.length);
    $('daily').innerHTML = daily.length ? `<div class="daily-grid"><div class="head">日期</div><div class="head">记录</div><div class="head">时长</div><div class="head">已标注</div><div class="head">自动检查通过</div><div class="head">已转换</div>${daily.map(item => `<div>${esc(item.date)}</div><div class="num">${fmt(item.records)}</div><div class="num">${fmtHours(item.hours)}</div><div class="num">${fmt(item.annotated)}</div><div class="num">${fmt(item.qc_passed)}</div><div class="num">${fmt(item.converted)}</div>`).join('')}</div>` : '暂无数据';
    renderTimeline(data.timeline || [], data.registered_robots || []);
    allRecords = (data.records || []).slice().sort((a,b) => String(b.recorded_at || b.recorded_date).localeCompare(String(a.recorded_at || a.recorded_date)));
    const robotValue = $('robotFilter').value;
    $('robotFilter').innerHTML = '<option value="">全部机器人</option>' + [...new Set([...allRecords.map(r => r.robot_id), ...(data.registered_robots || []).map(r => r.robot_id)])].sort().map(r => `<option value="${esc(r)}">${esc(r)}</option>`).join('');
    if ([...$('robotFilter').options].some(o => o.value === robotValue)) $('robotFilter').value = robotValue;
    if(!document.querySelector('[data-view="records"]').hidden) renderRecords();
  }


  let efficiencyRows=[];
  function renderEfficiency(value) {
    if(!$('efficiencyTable'))return;
    if(!value){$('efficiencyTable').textContent='每日统计暂不可用，后台恢复后会自动同步。';return;}
    const rows=value.rows||[],sum=value.summary||{},idle=value.downtime||{},rejected=value.rejection_reasons||{};
    efficiencyRows=rows;$('efficiencyExport').disabled=!rows.length;
    const n=v=>Number.isFinite(Number(v))?Number(v):0;
    const hours=v=>`${n(v).toFixed(2)} 小时`;
    const total=key=>n(sum[key] ?? rows.reduce((a,r)=>a+n(r[key]),0));
    const target=total('target_hours'),collected=total('collected_hours');
    const progress=target>0?collected/target*100:0;
    const targetPerDay=n(value.target_hours)||6;
    $('efficiencyTarget').textContent=`团队目标 ${targetPerDay} 小时 / 天`;
    $('efficiencyRange').textContent=`${value.start_date} — ${value.end_date} · ${fmt(rows.length)} 天`;
    const metrics=[
      ['采集时长',hours(collected),`${fmt(total('collected_count'))} 条已回流录制`],
      ['目标达成率',`${progress.toFixed(1)}%`,`目标 ${hours(target)} · 每天 ${targetPerDay} 小时`],
      ['每日差额累计',hours(total('shortfall_hours')),'逐日计算；超额采集不抵扣其他日期'],
      ['有效完成质检',`${fmt(total('first_qc_count'))} 条`,`覆盖录制 ${hours(total('qc_covered_hours'))}`],
      ['本轮质检结论',`${fmt(total('qc_approved_count'))} / ${fmt(total('qc_rejected_count'))}`,'通过 / 不通过 · 释放重审后重新计入']
    ];
    $('efficiencySummary').innerHTML=metrics.map(([a,b,c])=>`<div class="efficiency-stat"><span>${esc(a)}</span><strong>${esc(b)}</strong><small>${esc(c)}</small></div>`).join('');
    const generated=value.generated_at||value.last_updated;
    const updated=generated&&Number.isFinite(Date.parse(generated))?new Date(generated).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):beijingNow();
    const missingQc=n(value.missing?.missing_qc_timestamp);
    $('efficiencyNote').textContent=`${generated?'数据更新':'最近同步'}：${updated}（北京时间）。今天持续累计中；${targetPerDay} 小时为团队每日总采集目标，未设置排班的日期也展示目标。采集条数按开始日期，时长跨日拆分。质检覆盖时长为被检录制时长，不是质检员耗时。${missingQc ? ` ${fmt(missingQc)} 条历史质检缺少完成时间，未归入每日统计。` : ''}`;
    const headers=['日期','采集条数','采集小时','目标小时','达成率','目标差额（小时）','有效质检条数','质检覆盖小时','通过 / 不通过'];
    $('efficiencyTable').innerHTML=rows.length?`<table><thead><tr>${headers.map(h=>`<th scope="col">${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.slice().sort((a,b)=>b.date.localeCompare(a.date)).map(r=>{
      const pct=n(r.target_pct),today=r.date===new Date(Date.now()+8*3600000).toISOString().slice(0,10);
      return `<tr${today?' class="is-today"':''}><th scope="row">${esc(r.date)}${today?'<small>今天 · 持续累计</small>':''}</th><td>${fmt(r.collected_count)}</td><td>${n(r.collected_hours).toFixed(2)}</td><td>${n(r.target_hours).toFixed(1)}</td><td><div class="efficiency-progress"><span>${pct.toFixed(1)}%</span><i><b style="width:${Math.max(0,Math.min(100,pct))}%"></b></i></div></td><td>${n(r.shortfall_hours).toFixed(2)}</td><td>${fmt(r.first_qc_count)}</td><td>${n(r.qc_covered_hours).toFixed(2)}</td><td>${fmt(r.qc_approved_count)} / ${fmt(r.qc_rejected_count)}</td></tr>`;
    }).join('')}</tbody></table>`:'<p class="section-note">所选日期暂无可用统计。</p>';
    function reasonList(id,items,valueLabel,empty){
      $(id).innerHTML=items.length?items.map(item=>`<div class="reason-row${item.missing?' reason-missing':''}"><span>${esc(item.label)}</span><strong>${esc(valueLabel(item))}</strong></div>`).join(''):`<p class="section-note">${esc(empty)}</p>`;
    }
    const known=n(idle.known_hours),unknown=n(idle.unexplained_hours);
    $('efficiencyIdleNote').textContent=`已登记 ${hours(known)}；录制间未登记 ${hours(unknown)}。目标差额 ${hours(total('shortfall_hours'))} 仅表示未达目标，不能据此推断故障或人员原因。`;
    const idleReasons=(idle.reasons||[]).slice();
    if(unknown>0)idleReasons.push({label:'未登记原因的录制间隔',hours:unknown,missing:true});
    reasonList('efficiencyIdleReasons',idleReasons,r=>`${hours(r.hours)}${r.count!==undefined?` · ${fmt(r.count)} 次`:''}`,'此日期范围暂无空闲原因登记，可在采集时间轴补充。');
    $('efficiencyRejectedNote').textContent=`${fmt(rejected.rejected_count)} 条当前仍为不通过；${fmt(rejected.with_human_reason)} 条有人工说明，${fmt(rejected.without_human_reason)} 条未填写人工原因。按最近一次变为不通过的日期统计，后续编辑不重复计数；释放重审已撤销旧计数。多原因分别计数，不能相加作为总数。${n(rejected.without_any_reason_or_evidence)>0?` 其中 ${fmt(rejected.without_any_reason_or_evidence)} 条既无人工原因，也无可用技术问题证据，仍需复核。`:''}${n(rejected.missing_rejection_timestamp)>0?` ${fmt(rejected.missing_rejection_timestamp)} 条缺少拒绝时间，未归入日期。`:''}`;
    const human=(rejected.human||[]).map(r=>({...r,missing:r.key==='missing'}));
    const typical=(rejected.categories||[]).map(r=>({...r,label:r.key==='needs_review'?'原因仍待人工确认':r.label,missing:r.key==='needs_review'}));
    reasonList('efficiencyTypicalReasons',typical,r=>`${fmt(r.count)} 条 · 人工 ${fmt(r.human_count)} / 技术复核 ${fmt(r.technical_count)}${n(r.unresolved_count)?` / 待确认 ${fmt(r.unresolved_count)}`:''}`,'当前日期范围没有不通过记录。');
    if(n(rejected.without_human_reason)>0&&!human.some(r=>r.key==='missing'))human.push({label:'人工未填写原因',count:rejected.without_human_reason,missing:true});
    reasonList('efficiencyHumanReasons',human,r=>`${fmt(r.count)} 条`,'暂无人工拒绝原因。');
    const evidence=(rejected.evidence||[]).slice();
    if(n(rejected.no_evidence_count)>0)evidence.push({label:'暂无可用自动检查线索',count:rejected.no_evidence_count,missing:true});
    reasonList('efficiencyEvidenceReasons',evidence,r=>`${fmt(r.count)} 条`,'未发现自动检查问题。');
  }

  function renderNavigationConversion(value) {
    if(!$('navigationConversionHealth'))return;
    const p=value||{},counts=p.counts||{};
    const healthy=Boolean(p.worker_live)&&p.phase!=='error';
    const phases={idle:'持续运行 · 等待新数据',reconciling:'正在同步待转换记录',converting:'正在转换',waiting_for_storage:'等待存储恢复',error:'转换服务异常'};
    $('navigationConversionHealth').textContent=!value?'暂未获取转换状态':healthy?(phases[p.phase]||'后台持续运行'):'转换服务暂无有效心跳';
    if(p.worker_live&&p.phase==='error')$('navigationConversionHealth').textContent=phases.error;
    $('navigationConversionHealth').classList.toggle('is-error',!healthy||p.phase==='waiting_for_storage');
    const labels=[['succeeded','转换完成'],['running','转换中'],['queued','排队中'],['failed','转换失败'],['blocked','待满足条件']];
    $('navigationConversionStats').innerHTML=labels.map(([key,label])=>`<div><span>${esc(label)}</span><strong>${value?fmt(counts[key]??p[key]??0):'—'}</strong></div>`).join('');
    const stamp=value=>value&&Number.isFinite(Date.parse(value))?new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'';
    const scan=stamp(p.last_scan_at),last=stamp(p.last_completed_at);
    $('navigationConversionNote').textContent=`${scan?`队列更新：${scan}。`:''}${last?`最近完成：${last}。`:''}${p.current_session?`当前处理：${p.current_session}。`:''}${p.error?'转换状态读取异常，将自动重试。':''}录制转换与下方任务段自动标注分别统计。`;
  }

  let pointnavRows = [];
  const labelState = state => ({completed:'计算完成',running:'计算中',queued:'等待计算',failed:'计算失败'}[state] || state);
  function renderPointnav(data) {
    const p=data.pointnav_auto_labeling || {}, counts=p.counts || {};
    $('pointnavSummary').textContent=`${fmt(counts.completed || 0)} / ${fmt(p.total || 0)} 段完成`;
    $('pointnavHealth').textContent=p.worker_live ? '后台自动计算已开启 · 最多两个 CPU 进程 · 不占用 GPU' : '后台计算暂无有效心跳，已完成结果保留；请联系维护人员检查。';
    if(p.error) $('pointnavHealth').textContent+=` · ${p.error}`;
    $('pointnavStats').innerHTML=['completed','running','queued','failed'].map(key=>`<div class="idle-reason-card"><span>${labelState(key)}</span><strong>${fmt(counts[key] || 0)}</strong><small>个任务段</small></div>`).join('');
    $('pointnavCoverage').textContent=`已处理 ${fmt(p.frames || 0)} 帧；头部相机目标：深度确认可见 ${fmt(p.usable_visible || 0)} 帧，回退投影 ${fmt(p.usable_fallback || 0)} 帧。回退目标未经深度可见性确认；计算完成不等于所有帧都有有效像素目标。原始数据和原转换文件保留。`;
    pointnavRows=(data.records || []).flatMap(r=>(r.pointnav_auto_labels || []).map(item=>({...item,title:r.title || r.id,id:r.id})));
    renderPointnavList();
  }
  function renderPointnavList() {
    const query=$('pointnavSearch').value.trim().toLowerCase(),state=$('pointnavFilter').value;
    const rows=pointnavRows.filter(r=>(!state || r.state===state) && (!query || `${r.title} ${r.id} ${r.segment_id} ${r.output || r.source}`.toLowerCase().includes(query)));
    $('pointnavListCount').textContent=`符合条件 ${fmt(rows.length)} 段，显示前 ${Math.min(40,rows.length)} 段；可输入录制名或任务段继续查找。`;
    $('pointnavList').innerHTML=rows.slice(0,40).map(r=>`<article class="pointnav-result"><strong>${esc(labelState(r.state))} · ${esc(r.title)}</strong><small>${esc(r.segment_id || '')}${r.state==='completed' ? ` · ${fmt(r.frames)} 帧 · 可见 ${fmt(r.usable_visible)} / 回退 ${fmt(r.usable_fallback)}` : ''}</small>${r.error ? `<p class="pointnav-error">${esc(r.error)}</p>` : ''}${r.output ? `<code>${esc(r.output)}</code>` : ''}</article>`).join('') || '<p class="section-note">没有符合条件的点导航任务段。</p>';
  }
  $('pointnavSearch').oninput=renderPointnavList;
  $('pointnavFilter').onchange=renderPointnavList;

  function filteredRecords() {
    const search = $('recordSearch').value.trim().toLowerCase();
    return allRecords.filter(r => (!search || `${r.title} ${r.id}`.toLowerCase().includes(search)) &&
      (!$('modelFilter').value || modelFor(r.robot_id) === $('modelFilter').value) &&
      (!$('robotFilter').value || r.robot_id === $('robotFilter').value) &&
      (!$('reviewFilter').value || (r.annotation_status || 'draft') === $('reviewFilter').value));
  }
  function renderRecords() {
    const rows = filteredRecords();
    $('recordCount').textContent = `${fmt(rows.length)} / ${fmt(allRecords.length)} 条`;
    $('records').classList.toggle('empty', !rows.length);
    $('records').innerHTML = rows.length ? `<table><thead><tr><th>录制 / 质检入口</th><th>机型</th><th>机器人</th><th>录制日期</th><th>时长</th><th>任务</th><th>人工质检</th><th>自动检查*</th><th>转换</th></tr></thead><tbody>${rows.map(r => `<tr><td><a href="${esc(qcUrl(r.id))}" target="_blank" rel="noopener" title="${esc(r.id)}">${esc(r.title || r.id)} ↗</a></td><td>${esc(modelFor(r.robot_id))}</td><td>${esc(r.robot_id)}</td><td>${esc(r.start_at ? r.start_at.slice(0,19).replace('T',' ') : r.recorded_date)}</td><td>${fmtDuration(r.duration_s)}</td><td>${esc((r.task_types || []).join('、') || '未标注')}</td><td><span class="status ${r.annotation_status === 'approved' ? 'pass' : r.annotation_status === 'rejected' ? 'fail' : 'pending'}">${reviewText(r.annotation_status)}</span></td><td>${esc(statusText(r.qc_status))}</td><td>${esc(r.annotation_status === 'rejected' ? '无效，不转换' : conversionText(r.conversion_status))}</td></tr>`).join('')}</tbody></table><p class="section-note">* 人工拒绝的记录优先显示为未通过。</p>` : '没有符合筛选条件的录制';
  }
  $('recordSearch').oninput = renderRecords;
  $('modelFilter').onchange = renderRecords;
  $('robotFilter').onchange = renderRecords;
  $('reviewFilter').onchange = renderRecords;
  $('clearDates').onclick = () => { $('start').value = ''; $('end').value = ''; load(); };
  $('exportCsv').onclick = () => {
    const quote = value => {
      let s = String(value ?? '');
      if (/^[=+@\-\t\r]/.test(s)) s = "'" + s;
      return '"' + s.replaceAll('"','""') + '"';
    };
    const rows = [['录制ID','标题','机型','机器人','录制时间','时长秒','人工质检','转换状态'],
      ...filteredRecords().map(r => [r.id,r.title,modelFor(r.robot_id),r.robot_id,r.start_at || r.recorded_date,r.duration_s,reviewText(r.annotation_status),r.annotation_status === 'rejected' ? '无效，不转换' : conversionText(r.conversion_status)])];
    const blob = new Blob(['\ufeff' + rows.map(r => r.map(quote).join(',')).join('\r\n')], {type:'text/csv;charset=utf-8'});
    const url = URL.createObjectURL(blob); const a = document.createElement('a'); a.href = url; a.download = '真机录制明细.csv'; a.click(); setTimeout(() => URL.revokeObjectURL(url),1000);
  };
  document.querySelectorAll('[data-tab]').forEach(button => {
    button.onclick = () => {
      document.querySelectorAll('[data-tab]').forEach(b => { b.classList.toggle('on', b === button); b.setAttribute('aria-pressed', String(b === button)); });
      document.querySelectorAll('[data-view]').forEach(v => { v.hidden = v.dataset.view !== button.dataset.tab; });
      if(button.dataset.tab==='records') renderRecords();
    };
  });

  function renderBars(id, values, valueLabel = item => fmt(item.count)) {
    const root = $(id);
    values = values.filter(item => Number(item.count) > 0 || (id === 'robots' && Number(item.count) === 0));
    root.classList.toggle('empty', !values.length);
    if (!values.length) { root.textContent = id === 'failures' ? '暂无失败记录' : '暂无数据'; return; }
    const max = Math.max(1, ...values.map(item => Number(item.count)));
    root.innerHTML = values.slice(0, 20).map(item => `<div class="bar-row"><div class="bar-label" title="${esc(item.label)}">${esc(item.label)}</div><div class="bar-track"><div class="bar-fill" style="width:${Number(item.count) === 0 ? 0 : Math.max(2, Number(item.count) / max * 100)}%"></div></div><div class="bar-count">${esc(valueLabel(item))}</div></div>`).join('');
  }

  function renderTimeline(days, registered=[]) {
    if (window.CollectionIdle) { window.CollectionIdle.render(days,registered); return; }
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

  $('efficiencyApply')?.addEventListener('click',()=>load(false));
  $('efficiencyRolling')?.addEventListener('click',()=>{$('efficiencyStart').value='';$('efficiencyEnd').value='';load(false);});
  $('efficiencyExport')?.addEventListener('click',()=>{
    const quote=value=>{let s=String(value??'');if(/^[=+@\-\t\r]/.test(s))s="'"+s;return '"'+s.replaceAll('"','""')+'"';};
    const fields=['date','collected_count','collected_hours','target_hours','target_pct','shortfall_hours','first_qc_count','qc_covered_hours','qc_approved_count','qc_rejected_count','known_idle_hours','unexplained_idle_hours'];
    const rows=[['日期（北京时间）','采集条数','采集小时','团队目标小时','达成率百分比','逐日目标差额小时','有效完成质检条数','质检覆盖录制小时','本轮质检通过','本轮质检不通过','已登记空闲机器人小时','未登记录制间隔机器人小时'],...efficiencyRows.map(r=>fields.map(k=>r[k]))];
    const url=URL.createObjectURL(new Blob(['\ufeff'+rows.map(r=>r.map(quote).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}));
    const a=document.createElement('a');a.href=url;a.download=`每日采集质检_${efficiencyRows[0]?.date||''}_${efficiencyRows[efficiencyRows.length-1]?.date||''}.csv`;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  });
  $('efficiencyIdleLink')?.addEventListener('click',()=>{
    document.querySelector('[data-tab="timeline"]').click();
    const today=new Date(Date.now()+8*3600000).toISOString().slice(0,10);
    window.CollectionIdle?.selectDay($('efficiencyEnd').value||today);
    $('timelineDate').focus();
  });
  document.addEventListener('visibilitychange',()=>{
    if(document.hidden){liveState('页面休眠 · 返回时自动同步');return;}
    clearTimeout(refreshTimer);load(true);
  });
  $('apply').onclick = ()=>load(false);
  $('refresh').onclick = ()=>load(false);
  load();
})();
