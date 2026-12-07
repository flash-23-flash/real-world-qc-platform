'use strict';
(() => {
  const $ = (id, root = document) => root.getElementById(id);
  const node = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const compact = document.body.classList.contains('qc-only-platform');
  const rejectionReasons = {
    pose_gap: '位姿时间轴断档', pose_coverage: '轨迹首尾覆盖不足',
    invalid_images: '图像异常 / 解码失败', trajectory_sampling: '轨迹抽样 / 检测误判',
    odom_reset: '里程计坐标突然归零 / 跳变', needs_review: '原因待复核（请说明现象）', other: '其他原因'
  };
  const disclosure = (label, ...children) => { const box = node('details', 'qc-disclosure'); box.append(node('summary', '', label), ...children); return box; };
  const panel = document.createElement('section');
  panel.id = 'qc-workbench'; panel.className = 'panel qc-workbench qc-label-mode';
  panel.innerHTML = `
    <div class="panel-head"><div><h2>任务与 TAG 标注 <span id="qc-gate" class="pill">等待选择录制</span></h2><p>轨迹长度、轨迹类型、转弯程度自动生成；补全其余标注后确认并转换。</p></div><button id="qc-reload" class="quiet">刷新</button></div>
    <section id="qc-visible-report" class="qc-card" role="status" aria-live="polite"><strong>自动检查明细 · 等待选择录制</strong></section>
    <section id="qc-whole-trajectory" class="qc-card" role="status" aria-live="polite">
      <strong id="qc-whole-title">等待选择录制</strong><p id="qc-whole-reason"></p>
      <button id="qc-whole-retry" class="quiet" hidden>重新检查整条轨迹</button>
      <button id="qc-whole-reject" class="qc-reject-button" hidden>质检不通过</button>
    </section>
    <section class="qc-card qc-segment-card">
      <div class="qc-subhead"><span class="qc-hint">每个导航任务独立标注；时间可取回放游标。</span><button id="qc-add-segment" class="quiet">＋ 添加任务</button></div>
      <div id="qc-segments"></div>
      <div class="qc-submit-actions qc-actions"><label class="qc-operator">标注员<input id="qc-author" maxlength="128" placeholder="请填写姓名"></label><span id="qc-doc-meta" class="muted">未保存</span><span id="qc-tag-progress" class="qc-tag-progress"></span><button id="qc-save" class="quiet">保存草稿</button><button id="qc-reject" class="qc-reject-button">质检不通过</button><button id="qc-approve" class="primary">确认并转换</button></div>
      <div id="qc-form-message" role="status" hidden></div>
    </section>
    <div id="qc-background-tools" hidden><select id="qc-status"><option value="rejected">质检不通过</option><option value="draft">草稿</option><option value="approved">审核通过</option></select><div id="qc-auto-scan-state"></div><div id="qc-report"></div><button id="qc-scan-sample"></button><button id="qc-scan-full"></button><button id="qc-history"></button><div id="qc-history-list" hidden></div><input id="qc-version-label"><button id="qc-publish"></button><div id="qc-versions"></div></div>`;
  const anchor = $('annotation-panel'); if (anchor) anchor.insertAdjacentElement('afterend', panel);
  const sharedNotice = node('div', 'qc-shared-notice');
  sharedNotice.id = 'qc-shared-notice'; sharedNotice.hidden = true; sharedNotice.setAttribute('role', 'status');
  panel.querySelector('.panel-head').insertAdjacentElement('afterend', sharedNotice);
  const reviewNotes = node('section', 'qc-review-notes'); reviewNotes.hidden = true;
  const reviewNotesBody = node('p', 'qc-review-notes-body');
  reviewNotes.append(reviewNotesBody); $('qc-background-tools').append(reviewNotes);
  const segRoot = $('qc-segments');
  let readingDocument = false, documentReadController = null;
  let selectedId = null, docVersion = 0, documentData = {segments: []}, busy = false, csrfToken = '', reportRevision = null;
  let wholeTrajectory = {status:'idle'}, wholeTrajectoryController = null;
  function updateWholeGate() {
    const state=wholeTrajectory.status, good=state==='ready', bad=state==='unavailable';
    $('qc-whole-title').textContent=good?'整条轨迹检查正常':bad?'轨迹有问题 · 请标记质检不通过':state==='pending'?'正在检查整条录制的轨迹…':state==='idle'?'等待选择录制':'整条轨迹尚未检查完成';
    $('qc-whole-reason').textContent=good?`${wholeTrajectory.reason||'可以开始分段标注。'} 每个任务段仍会单独计算轨迹 TAG。`:bad?`${wholeTrajectory.reason} 请先核对回放，填写标注员姓名后点击“质检不通过”，无需继续分段。`:(wholeTrajectory.reason||'检查完成前暂不进入分段，可先查看回放。');
    $('qc-whole-trajectory').style.borderLeft=`4px solid ${bad?'#c43d3d':good?'#21826e':'#c68c27'}`;
    $('qc-whole-retry').hidden=['idle','pending','ready'].includes(state);
    $('qc-whole-retry').disabled=busy||!selectedId;
    $('qc-whole-reject').hidden=!bad;
    $('qc-whole-reject').disabled=busy||!loaded;
    segRoot.hidden=!good;
    for(const id of ['qc-add-segment','qc-approve','qc-save'])$(id).disabled=busy||!loaded||!good;
  }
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
  async function checkWholeTrajectory() {
    wholeTrajectoryController?.abort();
    const controller=wholeTrajectoryController=new AbortController(),sid=selectedId,generation=loadGeneration;
    wholeTrajectory={status:'pending'};updateWholeGate();
    if(!sid)return;
    try {
      const result=await waitTrajectoryRead(request,`/api/timeline/${encodeURIComponent(sid)}/trajectory?auto_tags=1&whole=1`,{
        signal:controller.signal,
        onPending:(_result,seconds)=>{
          if(generation!==loadGeneration||sid!==selectedId||controller!==wholeTrajectoryController)return;
          wholeTrajectory={status:'pending',reason:`正在提取整条轨迹，已等待 ${seconds} 秒。完成后会自动显示，可先查看画面，无需重复点击。`};updateWholeGate();
        }
      });
      if(generation!==loadGeneration||sid!==selectedId||controller!==wholeTrajectoryController)return;
      if(result.scope!=='full_recording'&&result.status!=='read_error')throw new Error('整条轨迹检查服务尚未就绪，请重试。');
      wholeTrajectory=result;updateWholeGate();
      if(loaded&&result.status==='ready')renderSegments();
    } catch(error) {
      if(generation!==loadGeneration||sid!==selectedId||controller!==wholeTrajectoryController)return;
      wholeTrajectory={status:'read_error',reason:error.name==='AbortError'?'轨迹读取已取消；尚不能判为质检不通过。':error.message};updateWholeGate();
    }
  }
  let currentReport = null, tagSchema = null, sharedSchema = null, draftConflict = false, segmentOrder = [];
  let initiatedScan = null;
  let dirty = false, loadGeneration = 0, operatorName = '', reportStamp = '', loaded = false, scanRunning = false, scanPollBusy = false, scanStamp = '';
  // Local recovery never submits or approves a document. Keep the original
  // server revisions so a restored draft cannot overwrite a colleague's work.
  // Resolving a conflict never writes or approves a review. The user compares
  // both versions, chooses a working copy, then explicitly submits with CAS.
  const compareButton=node('button','quiet','核对版本并保留标注');compareButton.id='qc-compare-version';
  panel.querySelector('.panel-head').append(compareButton);
  const conflictPanel=node('section','qc-card');conflictPanel.id='qc-version-conflict';conflictPanel.hidden=true;
  sharedNotice.insertAdjacentElement('afterend',conflictPanel);
  let conflictSnapshot=null;
  function reviewView(doc) {
    return {operator:doc.operator,status:doc.status,notes:doc.notes,rejection_reasons:doc.rejection_reasons,rejection_note:doc.rejection_note,global_tags:doc.global_tags,segments:doc.segments};
  }
  function downloadConflictBackup(value) {
    const url=URL.createObjectURL(new Blob([JSON.stringify(value,null,2)],{type:'application/json'}));
    const link=document.createElement('a');link.href=url;link.download=`qc-conflict-backup-${value.session_id}.json`;link.click();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
  }
  async function openVersionConflict() {
    if(!selectedId||!loaded)return;
    const sid=selectedId,generation=loadGeneration;
    if(dirty)persistDraft();
    setBusy(true);
    try {
      const [response,reportResponse]=await Promise.all([request(api('/qc/document')),request(api('/qc/report'))]);
      if(sid!==selectedId||generation!==loadGeneration)return;
      const remote=response.document||response,report=reportResponse.report||reportResponse;
      const local=structuredClone(collect());
      conflictSnapshot={sid,generation,local,remote,version:response.version??remote.version,report};
      conflictPanel.replaceChildren();conflictPanel.hidden=false;
      conflictPanel.append(node('strong','',`核对版本：本地 v${docVersion} → 服务器 v${conflictSnapshot.version}`));
      conflictPanel.append(node('p','',`服务器标注员：${remote.operator||'未填写'}；状态：${remote.status||'草稿'}。请选择继续使用哪份内容。此处不会提交，也不会自动覆盖服务器。`));
      const columns=node('div');columns.style.cssText='display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:12px';
      for(const [label,value] of [['本地未提交内容',local],['服务器最新内容',remote]]) {
        const box=node('div'),details=node('details'),pre=node('pre','',JSON.stringify(reviewView(value),null,2));
        pre.style.cssText='max-height:320px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere';
        box.append(node('strong','',label));
        for(const [i,s] of (value.segments||[]).entries())box.append(node('p','',`任务 ${i+1}：${s.task_type||'未选择'} · ${s.nav_start??'—'}–${s.nav_stop??'—'} 秒 · ${s.instruction||''}`));
        details.append(node('summary','','查看全部标注、TAG 和目标点'),pre);box.append(details);columns.append(box);
      }
      conflictPanel.append(columns);
      const reportDetails=node('details'),reportPre=node('pre','',JSON.stringify(report,null,2));
      reportPre.style.cssText='max-height:220px;overflow:auto;white-space:pre-wrap';
      reportDetails.append(node('summary','',`最新检查报告：${report.overall_status||'暂无'}（点击核对）`),reportPre);conflictPanel.append(reportDetails);
      const keep=node('button','quiet','保留本地内容，基于最新版本继续'),latest=node('button','quiet','采用服务器内容'),backup=node('button','quiet','下载两份内容备份');
      keep.id='qc-conflict-keep';latest.id='qc-conflict-latest';backup.id='qc-conflict-backup';
      keep.onclick=()=>resolveVersionConflict('local');latest.onclick=()=>resolveVersionConflict('remote');
      backup.onclick=()=>downloadConflictBackup({session_id:sid,...conflictSnapshot});
      conflictPanel.append(keep,latest,backup);
      status('请核对两份标注并选择；本地修改仍保留，尚未提交。','warning');
    }catch(error){status(`读取最新版本失败：${error.message}；本地标注保留。`,'error');}
    finally{if(sid===selectedId&&generation===loadGeneration)setBusy(false);}
  }
  async function resolveVersionConflict(choice) {
    const snapshot=conflictSnapshot;
    if(!snapshot||busy||snapshot.sid!==selectedId||snapshot.generation!==loadGeneration)return;
    if(JSON.stringify(collect())!==JSON.stringify(snapshot.local)) {await openVersionConflict();status('本地标注有新修改，已更新对比，请重新核对选择。','warning');return;}
    if(choice==='local'&&!confirm(`已核对服务器 v${snapshot.version}（${snapshot.remote.operator||'未填写姓名'}）的标注及最新报告？保留本地内容后，再点击“确认并转换”将用本地内容更新服务器标注；本步骤不会提交。`))return;
    setBusy(true);
    try {
      const [fresh,freshReport]=await Promise.all([request(api('/qc/document')),request(api('/qc/report'))]);
      if(snapshot.sid!==selectedId||snapshot.generation!==loadGeneration)return;
      const remote=fresh.document||fresh,report=freshReport.report||freshReport;
      if((fresh.version??remote.version)!==snapshot.version||report.report_revision!==snapshot.report.report_revision) {
        await openVersionConflict();status('核对期间服务器又有更新，请重新查看最新对比。','warning');return;
      }
      const backup={schema:1,session_id:selectedId,saved_at:Date.now(),local_version:docVersion,local_document:snapshot.local,server_document:remote,report};
      const backupKey=`vln.qc.conflict-backup.v1:${selectedId}:${newDraftId()}`;
      // Require a durable copy before changing the working version.
      localStorage.setItem(backupKey,JSON.stringify(backup));
      const previous=activeDraft;
      documentData=structuredClone(choice==='local'?snapshot.local:remote);
      docVersion=snapshot.version;documentData.version=docVersion;
      renderReport(report);draftReportRevision=report.report_revision||null;
      dirty=true;draftConflict=false;activeDraft=previous;draftWriteKey=null;
      $('qc-author').value=documentData.operator||'';$('qc-status').value=documentData.status||'draft';
      renderSegments();renderReviewNotes(documentData);persistDraft();
      conflictPanel.hidden=true;conflictSnapshot=null;sharedNotice.hidden=true;
      status(choice==='local'?'已保留本地标注并核对到最新版本；请检查后再次点击“确认并转换”。':'已采用服务器内容，原本地标注已备份；尚未提交。','warning');
      downloadConflictBackup(backup);
    }catch(error){status(`版本核对未完成：${error.message}；本地草稿保留，请勿清理浏览器数据。`,'error');}
    finally{if(snapshot.sid===selectedId&&snapshot.generation===loadGeneration)setBusy(false);}
  }
  compareButton.onclick=openVersionConflict;

  const draftPrefix = 'vln.qc.draft.v1:';
  // getRandomValues also works on the company's plain-HTTP endpoint.
  const newDraftId = () => Array.from(crypto.getRandomValues(new Uint32Array(4)), part => part.toString(16).padStart(8, '0')).join('');
  const drafts = new Map();
  let reviewerId = '', activeDraft = null, draftReportRevision = null, durableDraft = false, draftWriteKey = null;
  try { reviewerId = localStorage.getItem('vln.qc.declared-reviewer.v1') || ''; } catch (_) {}
  const draftTools = disclosure('本机草稿与恢复');
  draftTools.id = 'qc-local-drafts'; draftTools.hidden = true;
  const draftPicker = document.createElement('select'); draftPicker.id = 'qc-draft-picker'; draftPicker.setAttribute('aria-label', '本机草稿版本');
  const restoreDraftButton = node('button', 'quiet', '恢复所选草稿'); restoreDraftButton.id = 'qc-restore-draft';
  const exportDraftButton = node('button', 'quiet', '下载草稿备份'); exportDraftButton.id = 'qc-export-draft';
  const discardDraftButton = node('button', 'quiet', '放弃当前本机草稿'); discardDraftButton.id = 'qc-discard-draft';
  draftTools.append(node('p', 'qc-hint', '自动保存在当前浏览器，尚未同步给同事。换电脑前请点击“保存草稿”；清理浏览器数据会删除本机备份。'), draftPicker, restoreDraftButton, exportDraftButton, discardDraftButton);
  $('qc-segments').parentElement.append(draftTools);
  const draftGroup = (sid = selectedId, owner = reviewerId) => `${draftPrefix}${encodeURIComponent(sid)}:${encodeURIComponent(owner)}:`;
  function localDrafts() {
    const group = draftGroup();
    try {
      for (let index = 0; index < localStorage.length; index++) {
        const key = localStorage.key(index); if (!key?.startsWith(group)) continue;
        try {
          const value = JSON.parse(localStorage.getItem(key));
          if (value?.schema === 1 && value.session_id === selectedId && value.reviewer_id === reviewerId &&
              Number.isInteger(value.version) && value.version >= 0 && Array.isArray(value.document?.segments) &&
              value.document.segments.every(segment => segment && typeof segment === 'object' && !Array.isArray(segment)) &&
              typeof value.revision === 'string' && Number.isFinite(value.saved_at)) {
            value.parents = Array.isArray(value.parents) ? value.parents.filter(parent => typeof parent?.key === 'string' && parent.key.startsWith(group) && typeof parent.revision === 'string') : [];
            const memory = drafts.get(key);
            if (!memory || memory.durable || value.saved_at > memory.saved_at) drafts.set(key, {...value, key, durable: true});
          }
        } catch (_) { /* Keep unreadable storage intact; never replace server data with it. */ }
      }
    } catch (_) { /* In-memory fallback remains available if storage is disabled. */ }
    const values = [...drafts.values()].filter(value => value.key.startsWith(group));
    const superseded = new Set(values.flatMap(value => (value.parents || []).map(parent => `${parent.key}|${parent.revision}`)));
    return values.filter(value => !superseded.has(`${value.key}|${value.revision}`)).sort((a, b) => b.saved_at - a.saved_at);
  }
  function renderDraftTools() {
    const values = localDrafts(); draftTools.hidden = values.length < 2 && !draftConflict && !(!durableDraft && dirty);
    draftPicker.replaceChildren(...values.map(value => { const option = node('option', '', `${new Date(value.saved_at).toLocaleString('zh-CN', {hour12: false})} · 基于 v${value.version}${value.key === activeDraft?.key ? ' · 当前' : ''}`); option.value = value.key; return option; }));
    if (activeDraft) draftPicker.value = activeDraft.key;
    draftPicker.hidden = restoreDraftButton.hidden = values.length < 2;
  }
  function draftMeta() {
    $('qc-doc-meta').textContent = durableDraft ? `草稿已保存在本机 · 未同步 · 基于 v${docVersion}` : `本机保存失败，请点击“保存草稿”或下载备份 · 基于 v${docVersion}`;
  }
  function persistDraft() {
    if (!dirty || !loaded || !selectedId) return durableDraft;
    const value = structuredClone(collect());
    for(const card of segRoot.querySelectorAll('.qc-segment')){
      const segment=value.segments.find(s=>s.id===card.dataset.segmentId);
      if(segment && card.__localSharedRows)segment._local_shared_rows=card.__localSharedRows();
    }
    if (activeDraft?.durable && activeDraft.version === docVersion &&
        activeDraft.report_revision === draftReportRevision && JSON.stringify(activeDraft.document) === JSON.stringify(value)) {
      try { if (JSON.parse(localStorage.getItem(activeDraft.key))?.revision === activeDraft.revision) return true; } catch (_) {}
    }
    const key = draftWriteKey || `${draftGroup()}${newDraftId()}`;
    draftWriteKey = key;
    const parents = [...(activeDraft?.parents || [])];
    if (activeDraft && activeDraft.key !== key) parents.push({key: activeDraft.key, revision: activeDraft.revision});
    const entry = {schema: 1, session_id: selectedId, reviewer_id: reviewerId, version: docVersion,
      report_revision: draftReportRevision, saved_at: Date.now(), revision: newDraftId(), document: value, parents};
    durableDraft = false;
    try { localStorage.setItem(key, JSON.stringify(entry)); durableDraft = true; }
    catch (_) {
      // If a quota error left an older snapshot in this slot, retain its exact
      // revision as an ancestor for cleanup only after server save succeeds.
      try {
        const previous = JSON.parse(localStorage.getItem(key));
        if (previous?.revision && !parents.some(parent => parent.key === key && parent.revision === previous.revision)) parents.push({key, revision: previous.revision});
      } catch (_) {}
    }
    activeDraft = {...entry, key, durable: durableDraft}; drafts.set(key, activeDraft);
    draftMeta(); renderDraftTools(); return durableDraft;
  }
  function removeDraftBranch(entry) {
    if (!entry) return;
    for (const ref of [{key: entry.key, revision: entry.revision}, ...(entry.parents || [])]) {
      if (!ref.key.startsWith(draftGroup(entry.session_id, entry.reviewer_id))) continue;
      try { if (JSON.parse(localStorage.getItem(ref.key))?.revision === ref.revision) localStorage.removeItem(ref.key); } catch (_) {}
      if (drafts.get(ref.key)?.revision === ref.revision) drafts.delete(ref.key);
    }
  }
  function markDirty() {
    if (!dirty) draftReportRevision = reportRevision;
    dirty = true; persistDraft();
  }
  function sharedChanged() { document.dispatchEvent(new CustomEvent('vln:qc-saved', {detail: {session_id: selectedId}})); }
  function defaultOperator() { return window.VLNQCCollaboration?.operator?.()?.name || operatorName || ''; }
  function fillOperator(force = false) {
    for (const id of ['qc-author', 'qc-reviewer']) { const control = $(id); if (control && (force || !control.value)) control.value = defaultOperator(); }
  }
  const edited = event => {
    if (event.target.matches('[data-key], [data-shared], [data-tag-key], [data-tag-choice], [data-tag-custom], [data-obstacle-count], #qc-author, #qc-status')) { markDirty(); updateTagProgress(); }
  };
  panel.addEventListener('input', edited); panel.addEventListener('change', edited);
  const api = suffix => `/api/timeline/${encodeURIComponent(selectedId)}${suffix}`;
  async function request(url, options = {}) {
    const selected=selectedId,gen=loadGeneration;let tokenRetried=false;
    const readOnly = ['GET','HEAD'].includes((options.method || 'GET').toUpperCase());
    for (let attempt = 0; ; attempt++) {
      const response = await fetch(url, {cache: 'no-store', ...options});
      let body = {}; try { body = await response.json(); } catch (_) {}
      if (!response.ok) {
        if(!tokenRetried && response.status===403 && body.error==='Same-origin request and token required'
          && options.method==='POST' && selected && selectedId===selected && gen===loadGeneration
          && new URL(url,location.href).origin===location.origin
          && new URL(url,location.href).pathname.startsWith('/api/timeline/'+encodeURIComponent(selected)+'/qc/')
          && options.headers && 'X-Annotation-Token' in options.headers){
          tokenRetried=true;
          const doc=await request('/api/timeline/'+encodeURIComponent(selected)+'/qc/document');
          if(selectedId!==selected || gen!==loadGeneration)throw new Error('已切换录制，请在原录制核对草稿');
          if(typeof doc.csrf_token==='string' && doc.csrf_token && doc.csrf_token!==options.headers['X-Annotation-Token']){
            csrfToken=doc.csrf_token;
            options={...options,headers:{...options.headers,'X-Annotation-Token':csrfToken}};continue;
          }
        }
        // Transient capacity failures must not permanently disable the form.
        // Never retry POST: a lost response does not prove the write failed.
        if (readOnly && [429,502,503,504].includes(response.status) && attempt < 3) {
          if (options.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
          await new Promise(resolve => setTimeout(resolve, 400 * (2 ** attempt) + Math.random() * 200));
          if (options.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
          continue;
        }
        const error=new Error(body.error || body.message || `HTTP ${response.status}`);error.status=response.status;error.current=body.current;throw error;
      }
      return body;
    }
  }
  function status(text, cls = '') {
    const badge = $('qc-gate'); if (badge) { badge.textContent = text; badge.className = `pill ${cls}`; }
    const message = $('qc-form-message'); message.textContent = text; message.className = cls; message.hidden = !['error', 'warning'].includes(cls);
  }
  function setBusy(value) { busy = value; panel.querySelectorAll('button,input,select,textarea').forEach(control => { control.disabled = value || !selectedId || !loaded; }); if (!value) $('qc-reload').disabled = false; if (scanRunning) ['qc-scan-sample', 'qc-scan-full'].forEach(id => { $(id).disabled = true; }); updateWholeGate(); }
  function cursor() { const value = Number($('jump-time')?.value); return Number.isFinite(value) ? value : 0; }
  function input(label, key, value, type = 'text', attrs = {}) { const wrap = node('label', 'qc-field'); wrap.append(node('span', '', label)); const c = document.createElement(type === 'textarea' ? 'textarea' : 'input'); if (type !== 'textarea') c.type = type; c.dataset.key = key; c.value = value ?? ''; Object.entries(attrs).forEach(([k, v]) => c.setAttribute(k, v)); wrap.append(c); return wrap; }
  function select(label, key, value, choices) { const wrap = node('label', 'qc-field'); wrap.append(node('span', '', label)); const c = document.createElement('select'); c.dataset.key = key; choices.forEach(([v, t]) => { const o = document.createElement('option'); o.value = v; o.textContent = t; c.append(o); }); c.value = value || choices[0][0]; wrap.append(c); return wrap; }
  function checkbox(label, key, value) { const wrap = node('label', 'qc-check'); const c = document.createElement('input'); c.type = 'checkbox'; c.dataset.key = key; c.checked = value === true; c.indeterminate = value == null; wrap.append(c, node('span', '', label)); return wrap; }
  function controlValue(control) { return control.type === 'checkbox' ? (control.indeterminate ? null : control.checked) : control.type === 'number' ? (control.value === '' ? null : Number(control.value)) : control.value; }
  const tasks = [['', '请选择任务'], ['ObjectNav','ObjectNav 物体导航'],['PointNav','PointNav 点导航'],
    ['InstructionsFollow','InstructionsFollow 指令跟随'], ['LocoManipulation','LocoManipulation 移动操作']];
  const sharedTasks = {PointNav:'pointnav', ObjectNav:'objectnav', InstructionsFollow:'instructionsfollow', LocoManipulation:'loco-manipulation'};
  const supportedTask = value => Boolean(value) && tasks.some(([task]) => task === value);
  // Keep historical annotations inspectable/editable as drafts. Do not silently
  // remap a legacy task to the first currently supported option.
  const taskChoices = value => value && !supportedTask(value) ? [...tasks, [value, `${value} · 历史类型（当前不支持）`]] : tasks;
  let objectCategories = null;
  async function loadObjectCategories() {
    if (objectCategories) return;
    const data = await request('/objectnav_categories.json');
    if (!Array.isArray(data.categories) || data.categories.length !== 137 || data.categories.some((item, index) => item.id !== index || !item.en || !item.zh)) throw new Error('ObjectNav 类别表加载失败，请刷新或联系管理员');
    objectCategories = data.categories;
  }
  function categorySelection(segment) {
    const id = segment.object_category_id ?? segment.category_id;
    if (Number.isInteger(id) && objectCategories?.some(item => item.id === id)) return String(id);
    // Never guess an ID for existing free-text annotations, even exact spellings.
    return segment.category_is_custom || segment.object_category || segment.category ? 'other' : '';
  }
  function categoryFields(card) {
    const choice = card.querySelector('[data-key="object_category_choice"]').value;
    const custom = card.querySelector('[data-key="object_category"]').value.trim();
    const entry = choice !== '' && choice !== 'other' ? objectCategories.find(item => String(item.id) === choice) : null;
    const name = entry ? entry.en : choice === 'other' ? custom : '';
    return {category: name, object_category: name, category_id: entry?.id ?? null,
      object_category_id: entry?.id ?? null, category_en: entry?.en || '', category_zh: entry?.zh || '',
      category_is_custom: choice === 'other', object_category_custom: custom};
  }
  function pixelFields(card) {
    const camera = card.querySelector('[data-key="pixel_goal_camera"]')?.value.trim() || '';
    const xRaw = card.querySelector('[data-key="pixel_goal_x"]')?.value ?? '';
    const yRaw = card.querySelector('[data-key="pixel_goal_y"]')?.value ?? '';
    const x = xRaw === '' ? null : Number(xRaw), y = yRaw === '' ? null : Number(yRaw);
    const source = card.querySelector('[data-key="pixel_goal_source"]')?.value || '';
    const confidenceRaw = card.querySelector('[data-key="pixel_goal_confidence"]')?.value ?? '';
    const confidence = confidenceRaw === '' ? null : Number(confidenceRaw);
    const hasPoint = camera && Number.isFinite(x) && Number.isFinite(y) && x >= 0 && y >= 0;
    // Keep the timestamp selected by the replay image picker.  Without it a
    // converter could not associate this point with one retained frame
    // without guessing, so preserving it is part of the annotation contract.
    const previous = card.__pixelGoal || {};
    const timestamp = Number.isFinite(Number(previous.timestamp_s)) ? Number(previous.timestamp_s) : null;
    const previousMetadata = {};
    for (const key of ['image_width', 'image_height', 'sample_id', 'bag_timestamp_ns',
      'header_timestamp_ns', 'frame_id', 'coordinate_space', 'depth_validation']) {
      if (previous[key] != null) previousMetadata[key] = previous[key];
    }
    const point = hasPoint ? {camera, x: Math.round(x), y: Math.round(y), source: source || 'human',
      confidence: Number.isFinite(confidence) ? confidence : null, timestamp_s: timestamp,
      ...previousMetadata, ...(previous.depth_validation?.status !== 'missing' && card.__worldGoal?.world_frame && Array.isArray(card.__worldGoal?.world_xyz_m)
        ? {world_coordinate: card.__worldGoal} : {})} : null;
    card.__pixelGoal = point || {};
    return {pixel_goal: point, pixel_goal_camera: camera, pixel_goal_x: hasPoint ? Math.round(x) : null,
      pixel_goal_y: hasPoint ? Math.round(y) : null, pixel_goal_source: source,
      pixel_goal_confidence: Number.isFinite(confidence) ? confidence : null};
  }
  function addCategorySearch(picker, selected) {
    const selectControl = picker.querySelector('[data-key="object_category_choice"]');
    const search = document.createElement('input');
    search.type = 'search';
    search.className = 'qc-category-search';
    search.placeholder = '搜索类别 / 英文 / 中文 / ID';
    search.setAttribute('aria-label', '搜索 ObjectNav 类别');
    const filter = () => {
      const query = search.value.trim().toLocaleLowerCase();
      const current = selectControl?.value || selected || '';
      for (const option of [...(selectControl?.options || [])]) {
        const text = `${option.value} ${option.textContent || ''}`.toLocaleLowerCase();
        option.hidden = Boolean(query) && option.value !== current && !text.includes(query);
      }
      if (current && [...(selectControl?.options || [])].some(option => option.value === current && !option.hidden)) selectControl.value = current;
    };
    search.addEventListener('input', filter);
    picker.append(search);
    return search;
  }
  function renderReviewNotes(document) {
    const reasons = (document?.rejection_reasons || []).map(key => rejectionReasons[key]).filter(Boolean);
    const notes = [typeof document?.notes === 'string' ? document.notes.trim() : '',
      reasons.length ? '不通过原因：' + reasons.join('、') : '', document?.rejection_note || ''].filter(Boolean).join('\n');
    // Simplify the visible header only. Preserve original evidence/attribution
    // in documentData so displaying or saving a draft cannot change QC results.
    reviewNotesBody.textContent = notes.replace(
      /^(\d{4}-\d{2}-\d{2}｜flash) 委托的 AI 辅助质检（不是 flash 本人已观看全片的声明）$/gm,
      '$1 质检记录'
    );
    reviewNotes.hidden = !notes;
  }
  async function loadTagSchema() {
    if (tagSchema) return;
    const profile = await request('/api/timeline/qc/profile');
    const settings = profile.profile || profile;
    const schema = settings.annotation_tag_schema;
    if (!Array.isArray(schema?.fields) || settings.shared_tag_schema?.version !== 1) throw new Error('共用标签规则尚未同步，请刷新重试');
    sharedSchema = settings.shared_tag_schema;
    tagSchema = schema;
  }
  const tagValue = (segment, def) => segment.tags?.[def.key] ?? null;
  const automaticTrajectoryKeys = ['trajectory_length','trajectory_type','turning_level'];
  const trajectoryTagCache = new Map();
  const automaticTagLabel = (key,value) => key==='turning_level'
    ? ({straight:'直行',gentle:'轻缓',moderate:'中等',sharp:'急转'}[value] || value)
    : value==='degenerate' ? '退化 / 过短（<1m）'
    : tagSchema.fields.find(f=>f.key===key)?.options?.find(o=>o.value===value)?.label || value;
  async function fillAutomaticLength(card, segment) {
    // A newly loaded form may be rendered before its whole-recording gate.
    // Wait for that single job to complete before requesting every segment.
    if(wholeTrajectory.status!=='ready')return;
    const token=Symbol(),session=selectedId;card.__lengthToken=token;
    card.querySelector('.qc-trajectory-retry')?.remove();
    delete card.dataset.trajectoryError;
    delete card.dataset.trajectoryProblem;
    const previous=automaticTrajectoryKeys.map(k=>segment.tags?.[k]);
    const controls=automaticTrajectoryKeys.map(key=>{
      const wrap=card.querySelector(`[data-tag-field="${key}"]`);
      return {key,control:wrap.querySelector('[data-tag-key]'),display:wrap.querySelector('.qc-auto-length-display'),note:wrap.querySelector('small')};
    });
    const start=card.querySelector('[data-key="nav_start"]').value,stop=card.querySelector('[data-key="nav_stop"]').value;
    controls.forEach(f=>{f.control.value='';f.display.value='自动计算中…';f.note.textContent='NavArena coarse.v1 · 按任务段自动生成，无需人工标注';});
    try {
      if(start===''||stop===''||Number(stop)<=Number(start))throw new Error('请先填写有效任务起止时间');
      const cacheKey=JSON.stringify([session,Number(start),Number(stop)]);
      if(!trajectoryTagCache.has(cacheKey)){
        // The shared read belongs to the session/interval, never a DOM card.
        // A form rerender must not make a replacement card inherit a cancelled
        // promise just because the original card was removed.
        const sessionReadController=documentReadController;
        const pending=waitTrajectoryRead(request,`/api/timeline/${encodeURIComponent(session)}/trajectory?${new URLSearchParams({auto_tags:'1',start,stop})}`,{
          signal:sessionReadController?.signal,
          onPending:(_result,seconds)=>{
            if(!card.isConnected||session!==selectedId||card.__lengthToken!==token)return;
            controls.forEach(f=>{f.display.value='正在读取轨迹…';f.note.textContent=`后台计算中，已等待 ${seconds} 秒；完成后自动显示，无需重复点击。`;});
          }
        });
        trajectoryTagCache.set(cacheKey,pending);
        pending.then(d=>{
          if(!['ready','unavailable'].includes(d.status)){if(trajectoryTagCache.get(cacheKey)===pending)trajectoryTagCache.delete(cacheKey);}
          else setTimeout(()=>{if(trajectoryTagCache.get(cacheKey)===pending)trajectoryTagCache.delete(cacheKey);},60000);
        }).catch(()=>{if(trajectoryTagCache.get(cacheKey)===pending)trajectoryTagCache.delete(cacheKey);});
        if(trajectoryTagCache.size>60)trajectoryTagCache.delete(trajectoryTagCache.keys().next().value);
      }
      const result=await trajectoryTagCache.get(cacheKey);
      if(!card.isConnected||session!==selectedId||card.__lengthToken!==token)return;
      if(busy){setTimeout(()=>{if(card.isConnected)fillAutomaticLength(card,segment);},300);return;}
      if(result.status!=='ready'){
        const dataProblem=result.status==='unavailable'&&!result.diagnostics?.some(d=>d.code==='decode_error');
        card.dataset.trajectoryProblem=dataProblem?'data':result.status==='invalid_segment'?'segment':'read';
        card.dataset.trajectoryError=(dataProblem?'轨迹有问题：':'')+(result.reason||'暂时无法自动计算');
        throw new Error(card.dataset.trajectoryError);
      }
      delete card.dataset.trajectoryError;
      const source=result.source,metrics=result.metrics;
      card.__sharedTrajectory = {source:structuredClone(source), metrics:structuredClone(metrics), tags:structuredClone(result.tags)};
      const notes={
        trajectory_length:`${Number(metrics.path_length_m).toFixed(2)} m`,
        trajectory_type:`${metrics.turn_event_count} 次转弯${result.borderline.includes('trajectory_type')?' · 边界/短轨迹':''}`,
        turning_level:`累计转角 ${Number(metrics.total_abs_turn_deg).toFixed(1)}°`
      };
      controls.forEach(f=>{
        f.control.value=result.tags[f.key];f.display.value=automaticTagLabel(f.key,result.tags[f.key]);
        f.note.textContent=`自动 · ${notes[f.key]} · ${source.topic}${source.sampled?'（抽样位姿）':''} · NavArena coarse.v1`;
      });
      segment.tags={...(segment.tags||{}),...result.tags};
      updateTagProgress();
      if(automaticTrajectoryKeys.some((k,i)=>previous[i]!==result.tags[k]))markDirty();else if(dirty)persistDraft();
    } catch(e) {
      if(!card.isConnected||session!==selectedId||card.__lengthToken!==token)return;
      card.dataset.trajectoryError=e.message;
      const label=card.dataset.trajectoryProblem==='data'?'轨迹有问题':card.dataset.trajectoryProblem==='segment'?'请检查起止时间':'暂未读到轨迹 · 可重试';
      controls.forEach(f=>{f.display.value=label;f.note.textContent=e.message;});
      const retry=document.createElement('button');retry.type='button';retry.className='qc-trajectory-retry';retry.textContent='重新计算轨迹';
      retry.addEventListener('click',()=>{trajectoryTagCache.delete(JSON.stringify([session,Number(start),Number(stop)]));fillAutomaticLength(card,segment);});
      controls[0].note.parentElement.append(retry);
      updateTagProgress();
    }
  }

  const tagFilled = (def, value, tags = {}) => {
    if (def.required === false) return true;
    if (def.key === 'obstacle_count' && (Object.hasOwn(tags, 'dynamic_obstacles') || Object.hasOwn(tags, 'static_obstacles'))) {
      return Number.isInteger(tags.dynamic_obstacles) && tags.dynamic_obstacles >= 0 &&
        Number.isInteger(tags.static_obstacles) && tags.static_obstacles >= 0;
    }
    if (def.input === 'boolean') return typeof value === 'boolean';
    if (def.input === 'multiselect') return Array.isArray(value) && value.length > 0 && (!value.includes('other') || Boolean(tags[def.custom_key]?.trim()));
    return typeof value === 'string' && Boolean(value.trim()) && (def.input !== 'select' || def.options.some(option => option.value === value));
  };
  function tagField(def, segment) {
    const multi = def.input === 'multiselect', wrap = node(multi ? 'fieldset' : 'label', 'qc-field qc-tag-field');
    wrap.dataset.tagField = def.key;
    const caption = node(multi ? 'legend' : 'span', 'qc-tag-label', `${def.label}${def.input === 'text' ? '' : '：'}`);
    if (def.required !== false) caption.append(node('b', 'qc-required', '*')); wrap.append(caption);
    const value = tagValue(segment, def);
    if (automaticTrajectoryKeys.includes(def.key)) {
      const hidden=document.createElement('input');hidden.type='hidden';hidden.dataset.tagKey=def.key;hidden.value='';
      const display=document.createElement('input');display.type='text';display.readOnly=true;display.className='qc-auto-length-display';display.value='自动计算中…';
      wrap.append(hidden,display,node('small','qc-field-note','无需人工选择，按任务段轨迹自动填写'));
      return wrap;
    }
    if (multi) {
      const choices = node('div', 'qc-tag-options');
      const groups = new Map();
      function addGroup(title, values) {
        const box = node('div', 'qc-obstacle-group');
        box.style.flexBasis = '100%';
        const options = node('div', 'qc-tag-options');
        box.append(node('strong', '', title), options);
        choices.append(box);
        values.forEach(key => groups.set(key, options));
      }
      if (def.groups) {
        for (const [title, values] of Object.entries(def.groups)) addGroup(title, values);
        const legacy = (Array.isArray(value) ? value : []).filter(key => key !== 'none' && !groups.has(key));
        if (legacy.length) addGroup('已选历史标签', legacy);
      }
      def.options.forEach(option => {
        if (def.groups && option.value !== 'none' && !groups.has(option.value)) return;
        const label = node('label', 'qc-tag-option'), control = document.createElement('input');
        control.type = 'checkbox'; control.value = option.value; control.dataset.tagChoice = def.key;
        control.checked = Array.isArray(value) && value.includes(option.value);
        control.addEventListener('change', () => {
          if (control.checked) choices.querySelectorAll('input').forEach(other => { if ((control.value === 'none' || other.value === 'none') && other !== control) other.checked = false; });
          const custom = wrap.querySelector('[data-tag-custom]'); if (custom) custom.hidden = ![...choices.querySelectorAll('input:checked')].some(item => item.value === 'other');
        });
        label.append(control, node('span', '', option.label));
        if (def.examples?.[option.value]) label.title = def.examples[option.value];
        (groups.get(option.value) || choices).append(label);
      });
      wrap.append(choices);
      if (def.custom_key) {
        const custom = document.createElement('input'); custom.type = 'text'; custom.dataset.tagCustom = def.custom_key;
        custom.value = segment.tags?.[def.custom_key] || ''; custom.maxLength = 512; custom.placeholder = '请填写特殊物体名称';
        custom.hidden = !Array.isArray(value) || !value.includes('other'); wrap.append(custom);
      }
    } else {
      const control = document.createElement(def.input === 'text' ? 'input' : 'select');
      control.dataset.tagKey = def.key; control.required = def.required !== false;
      if (def.input === 'text') { control.type = 'text'; control.maxLength = 512; control.placeholder = `填写${def.label}`; control.value = value ?? ''; }
      else {
        const options = def.input === 'boolean' ? [{value: true, label: '是'}, {value: false, label: '否'}] : def.options;
        const empty = node('option', '', '请选择'); empty.value = ''; control.append(empty);
        options.forEach(option => { const item = node('option', '', option.label); item.value = String(option.value); control.append(item); });
        control.value = value === null ? '' : String(value);
      }
      wrap.append(control);
    }
    if (def.key === 'narrow_passage') wrap.append(node('small', 'qc-field-note', '左右与障碍物间隔约 10 cm'));
    return wrap;
  }
  function obstacleCountField(segment) {
    const wrap = node('div', 'qc-field qc-tag-field qc-obstacle-count-field');
    wrap.dataset.tagField = 'obstacle_count';
    const caption = node('span', 'qc-tag-label', '\u969c\u788d\u7269\u6570\u91cf');
    wrap.append(caption);
    const values = segment.tags || {};
    const legacy = typeof values.obstacle_count === 'string' ? values.obstacle_count : '';
    const fields = node('div', 'qc-obstacle-count-inputs');
    for (const [kind, label, key] of [['dynamic', '\u52a8\u6001\u969c\u788d\u7269', 'dynamic_obstacles'], ['static', '\u9759\u6001\u969c\u788d\u7269', 'static_obstacles']]) {
      const item = node('label', 'qc-obstacle-count-input'); item.append(node('span', '', label));
      const input = document.createElement('input'); input.type = 'number'; input.min = '0'; input.step = '1'; input.dataset.obstacleCount = kind;
      input.placeholder = '\u6570\u91cf'; input.value = values[key] ?? '';
      if (input.value === '' && legacy && kind === 'static' && /^\d+$/.test(legacy.trim())) input.value = legacy.trim();
      item.append(input); fields.append(item);
    }
    wrap.append(fields, node('small', 'qc-field-note', '\u8bf7\u5206\u522b\u586b\u5199\u52a8\u6001\u4e0e\u9759\u6001\u969c\u788d\u7269\u6570\u91cf'));
    return wrap;
  }
  function readTags(card, previous = {}) {
    const tags = structuredClone(previous);
    tagSchema.fields.forEach(def => {
      if (def.key === 'task_label') {
        const task = card.__taskType;
        if (supportedTask(task)) tags[def.key] = task;
        return;
      }
      if (def.key === 'robot_type' && card.__readShared) {
        tags.robot_type = card.querySelector('[data-shared="robot_type"]').value || tags.robot_type || 'unknown';
        return;
      }
      const wrap = card.querySelector(`[data-tag-field="${def.key}"]`);
      if (!wrap) return;
      if (def.key === 'obstacle_count') {
        const raw = kind => wrap.querySelector(`[data-obstacle-count="${kind}"]`)?.value.trim() || '';
        const dynamic = raw('dynamic'), statik = raw('static');
        const number = value => value === '' ? null : (/^\d+$/.test(value) ? Number(value) : value);
        tags.dynamic_obstacles = number(dynamic); tags.static_obstacles = number(statik);
        tags.obstacle_count = dynamic !== '' && statik !== '' ? `dynamic:${dynamic};static:${statik}` : (tags.obstacle_count || '');
        return;
      }
      if (def.input === 'multiselect') {
        tags[def.key] = [...wrap.querySelectorAll('[data-tag-choice]:checked')].map(control => control.value);
        if (def.custom_key) tags[def.custom_key] = wrap.querySelector('[data-tag-custom]')?.value.trim() || '';
      } else {
        const value = wrap.querySelector('[data-tag-key]').value;
        tags[def.key] = def.input === 'boolean' ? (value === '' ? null : value === 'true') : value.trim();
      }
    });
    return tags;
  }
  function updateTagProgress() {
    if (!tagSchema) return;
    const visibleFields = tagSchema.fields.filter(def => def.key !== 'task_label' && def.required !== false);
    const cards = [...segRoot.querySelectorAll('.qc-segment')]; let done = 0;
    cards.forEach(card => { const tags = readTags(card); visibleFields.forEach(def => { if (tagFilled(def, tags[def.key], tags)) done++; }); });
    const reviewed=cards.filter(card=>!card.__sharedIssue?.()).length;
    $('qc-tag-progress').textContent = `任务 TAG ${done} / ${cards.length * visibleFields.length} · 共用标签 ${reviewed} / ${cards.length} 段`;
    panel.querySelectorAll('[aria-invalid="true"]').forEach(control => { if (control.value?.trim()) control.removeAttribute('aria-invalid'); });
  }
  const sharedNames = {
    unknown:'未知', not_applicable:'无本体（不适用）', teleop:'遥操', bodyless:'无本体',
    normal:'正常', flawed:'瑕疵', discard:'丢弃', dagger:'DAgger', test:'测试',
    pedestrian:'行人', animal:'动物', adult:'成人', child:'小孩', elderly_with_cane:'拄拐老人',
    dog:'狗', cat:'猫', static:'静止交互', crossing:'横穿', meeting:'相向',
    overtaking:'超越', waiting:'等待', nudge:'轻推', admitted:'按规则准入', hold:'暂缓'
  };
  function sharedOptions(control, values, value, blank='请选择') {
    control.replaceChildren(new Option(blank, ''));
    for (const entry of values) {
      const key = typeof entry === 'string' ? entry : entry.value;
      control.add(new Option(entry.label || sharedNames[key] || key, key));
    }
    if (value && ![...control.options].some(o => o.value === value)) control.add(new Option(value + '（原值）', value));
    control.value = value || '';
  }
  function sharedControl(box, key, label, initial, options, hint='') {
    const wrap = node('label','qc-field');
    wrap.append(node('span','',label));
    const control = document.createElement(options ? 'select' : 'input');
    control.dataset.shared = key;
    if (options) sharedOptions(control, options, initial);
    else { control.type = 'text'; control.value = initial ?? ''; control.maxLength = 512; }
    wrap.append(control);
    if (hint) wrap.append(node('small','qc-field-note',hint));
    box.append(wrap);
    return control;
  }
  function sharedButton(label, callback) {
    const b = node('button','quiet',label); b.type='button'; b.onclick=callback; return b;
  }
  function sharedRows(box, title, initial, buildRow) {
    const rows = node('div','qc-shared-rows');
    function add(record) {
      const line = node('div','qc-fields qc-tag-fields');
      line.readRow = buildRow(line, record);
      line.append(sharedButton('移除此项', () => { line.remove(); markDirty(); }));
      rows.append(line);
    }
    initial.forEach(add);
    box.append(rows, sharedButton('添加' + title, () => { add({}); markDirty(); rows.lastElementChild.querySelector('select,input')?.focus(); }));
    return () => [...rows.children].map(line => line.readRow());
  }
  function sharedEditor(card, segment) {
    const prior = segment.shared_review || {};
    const defs = sharedSchema.options;
    const section = node('section','qc-tag-section');
    section.dataset.sharedEditor = 'true';
    section.append(node('h4','','真机与仿真共用标签'));
    const grid = node('div','qc-fields qc-tag-fields'); section.append(grid);
    const form = {};
    const control = (key, label, options, hint) => form[key] = sharedControl(grid,key,label,prior[key],options,hint);
    control('robot_type','机器本体',defs.robot_type,segment.tags?.robot_type ? '原标注：' + segment.tags.robot_type + '；请按设备台账核对。' : '按设备台账核对，型号不明可选未知。');
    control('platform_source','采集方式',defs.platform_source,'留空时由录制元数据判定。');
    control('real_data_type','数据用途',defs.real_data_type,'普通、DAgger 或测试，按采集任务确认。');
    const quality = control('data_quality','数据质量 *',defs.data_quality);
    const sceneBox = disclosure('场景类型（支持多个场所）'); section.append(sceneBox);
    sceneBox.append(node('p','qc-hint','按已确认的采集地点选择。雪花数据可选“办公商务场景 / 办公空间”，地点填写 xuehua。'));
    const scenes = sharedSchema.scenes;
    const originalScenes = (prior.scene_asset || []).map((row,index)=>({...row,isPrimary:index===prior.primary_scene_index}));
    const readScenes = sharedRows(sceneBox,'场所',originalScenes,(line,row) => {
      const p = sharedControl(line,'primary','一级场景',row.primary,Object.keys(scenes));
      const s = sharedControl(line,'secondary','二级场景',row.secondary,scenes[p.value] || []);
      const site = sharedControl(line,'site','地点标识',row.site);
      const main = sharedControl(line,'is_primary','已确认主场所'); main.type='checkbox'; main.checked=Boolean(row.isPrimary);
      main.addEventListener('change',()=>{
        if(main.checked)sceneBox.querySelectorAll('[data-shared="is_primary"]').forEach(c=>{if(c!==main)c.checked=false;});
      });
      p.addEventListener('change',()=>sharedOptions(s,scenes[p.value] || [],''));
      return () => ({primary:p.value, secondary:s.value, site:site.value.trim(), isPrimary:main.checked});
    });
    const observed = (key,label,emptyLabel,initial) => {
      const box = disclosure(label); section.append(box);
      const mode = sharedControl(box,key,label,initial,[
        {value:'unknown',label:'未知 / 无证据'}, {value:'none',label:emptyLabel}, {value:'present',label:'有记录'}]);
      const inner=node('div'); box.append(inner);
      const apply=()=>{inner.hidden=mode.value!=='present';}; mode.addEventListener('change',apply); apply();
      return {box,mode,inner};
    };
    const savedRows=segment._local_shared_rows || {};
    const placements = savedRows.placements || Object.entries(prior.static_obstacle || {}).map(([category,count])=>({category,count}));
    const statik = observed('static_status','静态障碍物布置','已确认没有布置',savedRows.staticMode || (prior.static_obstacle==null?'unknown':placements.length?'present':'none'));
    const staticEvidence = sharedControl(statik.box,'static_evidence','布置依据',prior.static_evidence,null,'填写布置清单、物体实例或现场记录。');
    const readPlacements = sharedRows(statik.inner,'物体类别',placements,(line,row) => {
      const cat=sharedControl(line,'placement_category','清单中的物体类别',row.category);
      const count=sharedControl(line,'count','实际放置件数',row.count); count.type='number'; count.min='1'; count.step='1';
      return ()=>({category:cat.value.trim(),count:count.value===''?null:Number(count.value)});
    });
    const events = savedRows.events || prior.dynamic_obstacle || [];
    const dyn = observed('dynamic_status','动态交互事件','已确认没有交互',savedRows.dynamicMode || (prior.dynamic_obstacle==null?'unknown':events.length?'present':'none'));
    const dynamicEvidence = sharedControl(dyn.box,'dynamic_evidence','核对依据',prior.dynamic_evidence,null,'确认没有交互时，填写已核对的回放时段。');
    const readEvents = sharedRows(dyn.inner,'交互事件',events,(line,row) => {
      const id=sharedControl(line,'object_id','对象标识',row.object_id);
      const cat=sharedControl(line,'category','交互对象',row.category,Object.keys(defs.interaction_subtypes));
      const sub=sharedControl(line,'subtype','对象子类',row.subtype,defs.interaction_subtypes[cat.value] || []);
      cat.addEventListener('change',()=>sharedOptions(sub,defs.interaction_subtypes[cat.value] || [],''));
      const mode=sharedControl(line,'mode','交互模式',row.mode,defs.interaction_modes);
      const times=['start_s','end_s'].map((k,i)=>{
        const t=sharedControl(line,k,i?'结束（段内秒）':'开始（段内秒）',row[k]);
        t.type='number';t.step='any';t.min='0';return t;
      });
      const e=sharedControl(line,'evidence','事件证据',row.evidence,null,'关联帧、回放时段或来源记录。');
      return ()=>({object_id:id.value.trim(),category:cat.value,subtype:sub.value,mode:mode.value,
        start_s:times[0].value===''?null:Number(times[0].value),end_s:times[1].value===''?null:Number(times[1].value),evidence:e.value.trim()});
    });
    const geometry=disclosure('窄道与全身避障'); section.append(geometry);
    const geo= [
      ['is_narrow_corridor','窄道','corridor_evidence','给出两侧净空均 ≤ 0.10 m 且累计 ≥ 0.50 m 的判定依据，包括本体、轨迹和几何来源。'],
      ['3d_obstacle','悬空障碍物影响通行','obstacle_3d_evidence','填写障碍实例、帧或时段、整机外形、三维障碍与实际轨迹的判定规则及来源。']
    ].map(([key,label,ref,hint]) => {
      const flag=sharedControl(geometry,key,label,prior[key]==null?'unknown':String(prior[key]),[
        {value:'unknown',label:'未知 / 无证据'}, {value:'true',label:'是'}, {value:'false',label:'否'}]);
      const evidence=sharedControl(geometry,ref,'判定依据',prior[ref],null,hint);
      return {key,ref,flag,evidence};
    });
    const length=sharedControl(geometry,'corridor_joint_length_m','两侧净空均 ≤ 0.10 m 的累计路程（m）',prior.corridor_joint_length_m);
    length.type='number'; length.min='0'; length.step='any';
    card.__localSharedRows=()=>({staticMode:statik.mode.value,placements:readPlacements(),dynamicMode:dyn.mode.value,events:readEvents()});
    card.__readShared = () => {
      const result = {...prior};
      for (const [key,c] of Object.entries(form)) result[key] = c.value.trim();
      for(const key of ['robot_type','platform_source','real_data_type','training_admission','data_quality'])if(!result[key])delete result[key];
      if (prior.data_quality !== quality.value) {
        for (const key of ['quality_reason','quality_evidence','training_admission','training_admission_evidence']) delete result[key];
      } else if (result.training_admission === 'admitted' && !result.training_admission_evidence?.trim()) {
        delete result.training_admission;
      }
      const t=sharedTasks[card.__taskType];
      if (t) result.task_type=t; else delete result.task_type;
      const sceneRows=readScenes();
      result.scene_asset=sceneRows.map(({primary,secondary,site})=>({primary,secondary,site}));
      const mainIndex=sceneRows.findIndex(row=>row.isPrimary);
      if(mainIndex>=0)result.primary_scene_index=mainIndex; else delete result.primary_scene_index;
      result.static_obstacle=statik.mode.value==='unknown'?null:statik.mode.value==='none'?{}:
        Object.fromEntries(readPlacements().map(x=>[x.category,x.count]));
      result.static_evidence=staticEvidence.value.trim();
      result.dynamic_obstacle=dyn.mode.value==='unknown'?null:dyn.mode.value==='none'?[]:readEvents();
      result.dynamic_evidence=dynamicEvidence.value.trim();
      for (const {key,ref,flag,evidence} of geo) {
        result[key]=flag.value==='unknown'?null:flag.value==='true';
        result[ref]=evidence.value.trim();
      }
      result.corridor_joint_length_m=length.value===''?null:Number(length.value);
      const tr=card.__sharedTrajectory;
      if (tr) result.trajectory=tr; else delete result.trajectory;
      return result;
    };
    card.__sharedIssue = (draft=false) => {
      if(statik.mode.value==='present'){
        const list=readPlacements();
        if(!list.length || list.some(x=>!x.category || !Number.isInteger(x.count) || x.count<=0))return '请补全放置物体的类别与正整数件数';
        if(new Set(list.map(x=>x.category)).size!==list.length)return '请合并相同放置物体类别的件数';
      }
      if(dyn.mode.value==='present'&&!readEvents().length)return '请添加交互事件，或选择未知 / 确认没有交互';
      if(draft)return '';
      if(readScenes().some(s=>!s.primary || !s.secondary))return '请补全场所的一级和二级分类，或移除此项';
      if(statik.mode.value!=='unknown'&&!staticEvidence.value.trim())return '请填写静态障碍物的布置依据';
      if(dyn.mode.value==='none'&&!dynamicEvidence.value.trim())return '请填写已核对的无交互回放时段';
      if(dyn.mode.value==='present' && readEvents().some(e=>!e.object_id || !e.category || !e.subtype || !e.mode || e.start_s==null || e.end_s==null || e.end_s<e.start_s || !e.evidence))return '请补全动态交互的对象、模式、段内起止秒数和证据';
      if(geo.some(g=>g.flag.value!=='unknown'&&!g.evidence.value.trim()))return '请填写窄道或悬空障碍物的判定依据';
      if(geo[0].flag.value!=='unknown' && (length.value==='' || Number(length.value)<0 || (Number(length.value)>=0.5)!==(geo[0].flag.value==='true')))return '请核对窄道结论与双侧净空达标的累计路程（阈值 0.50 m）';
      if(!quality.value)return '请选择数据质量';
      return '';
    };
    return section;
  }
  function renderSegments(firstSegmentId = null) {
    if(wholeTrajectory.status!=='ready'){segRoot.replaceChildren();updateWholeGate();return;}
    segRoot.replaceChildren(); const segments = documentData.segments || [];
    if (!segments.length) { segRoot.append(node('p', 'empty qc-empty', '点击“添加任务”开始标注。')); updateTagProgress(); return; }
    const indexed = new Map(segments.map((segment, index) => {
      segment.id ||= `segment-${newDraftId()}`;
      return [segment.id, {segment, index}];
    }));
    segmentOrder = segmentOrder.filter(id => indexed.has(id));
    for (const id of indexed.keys()) if (!segmentOrder.includes(id)) segmentOrder.push(id);
    if (firstSegmentId && indexed.has(firstSegmentId)) segmentOrder = [firstSegmentId, ...segmentOrder.filter(id => id !== firstSegmentId)];
    segmentOrder.forEach(id => {
      const {segment, index} = indexed.get(id);
      const card = node('article', 'qc-segment');
      card.dataset.segmentId = segment.id;
      card.__taskType = segment.task_type;
      card.__sharedTrajectory = segment.shared_review?.trajectory || null;
      const head = node('div', 'qc-segment-head'); head.append(node('strong', '', `任务 ${index + 1}`));
      const remove = node('button', 'quiet qc-remove', '删除任务'); remove.type = 'button';
      remove.onclick = () => { collect(); documentData.segments.splice(index, 1); renderSegments(); markDirty(); }; head.append(remove); card.append(head);
      const categoryChoice = categorySelection(segment);
      const categoryPicker = select('目标物体类别', 'object_category_choice', categoryChoice, [['', '请选择目标类别'], ...objectCategories.map(item => [String(item.id), `${item.id} · ${item.en} · ${item.zh}`]), ['other', '其他（自定义填写）']]);
      addCategorySearch(categoryPicker, categoryChoice);
      const customCategory = segment.object_category_custom ?? (categoryChoice === 'other' ? segment.object_category || segment.category || '' : '');
      const main = node('div', 'qc-fields qc-task-fields');
      main.append(select('导航任务', 'task_type', segment.task_type, taskChoices(segment.task_type)), input('导航指令 / 目标描述', 'instruction', segment.instruction, 'text', {maxlength: '16000', placeholder: '填写与本任务一致的导航指令'}), categoryPicker, input('其他物体类别', 'object_category', customCategory, 'text', {maxlength: '128'}));
      const pixel = segment.pixel_goal || {};
      const world = pixel.depth_validation?.status === 'missing' ? {} : pixel.world_coordinate || segment.world_coordinate || {};
      card.__pixelGoal = pixel;
      card.__worldGoal = world;
      main.append(input('\u76ee\u6807\u50cf\u7d20\u76f8\u673a\uff08\u70b9\u51fb\u5934\u90e8\u6df1\u5ea6\u56fe\u81ea\u52a8\u586b\u5199\uff09', 'pixel_goal_camera', pixel.camera, 'text', {maxlength: '160', readonly: 'readonly'}),
        input('\u76ee\u6807\u50cf\u7d20 X', 'pixel_goal_x', pixel.x ?? '', 'number', {min: '0', step: '1', readonly: 'readonly'}),
        input('\u76ee\u6807\u50cf\u7d20 Y', 'pixel_goal_y', pixel.y ?? '', 'number', {min: '0', step: '1', readonly: 'readonly'}),
        select('\u50cf\u7d20\u6807\u6ce8\u6765\u6e90', 'pixel_goal_source', pixel.source || '', [['', '\u672a\u6807\u6ce8'], ['human', '\u4eba\u5de5\u70b9\u9009'], ['ai', 'AI \u5efa\u8bae\uff08\u5f85\u786e\u8ba4\uff09']]),
        input('AI \u7f6e\u4fe1\u5ea6\uff08\u9009\u586b\uff09', 'pixel_goal_confidence', pixel.confidence ?? '', 'number', {min: '0', max: '1', step: '0.01'}));
      const worldBox = node('div', 'qc-world-goal-fields');
      const worldPosition = world.position || world.coordinates || world.point || world;
      const worldFrame = world.world_frame || world.frame_id || world.frame || world.coordinate_frame || '';
      const worldValid = Boolean(worldFrame) && Array.isArray(world.world_xyz_m) && world.world_xyz_m.length === 3 && world.world_xyz_m.every(value => Number.isFinite(Number(value)));
      const worldStatus = node('small', 'qc-world-goal-status', worldValid ? `\u5df2\u8bb0\u5f55\u4e16\u754c\u5750\u6807\uff08${worldFrame}\uff09` : '\u70b9\u51fb\u5934\u90e8\u6df1\u5ea6\u56fe\u540e\uff0c\u8f6c\u6362\u65f6\u7528\u540c\u5e27\u6df1\u5ea6\u3001\u6807\u5b9a\u548c odom \u751f\u6210\u4e16\u754c\u5750\u6807');
      if (pixel.depth_validation?.status === 'missing') {
        worldStatus.textContent = '目标像素已记录，原始深度缺失（0）；可保存标注，三维坐标待补充。请切换帧点选同一目标的有效表面，不要改点地面。';
        worldStatus.dataset.depthStatus = 'missing';
      }
      worldBox.append(input('\u4e16\u754c\u5750\u6807\u7cfb\uff08odom\uff09', 'world_goal_frame', worldFrame, 'text', {maxlength: '160', readonly: 'readonly'}),
        input('\u4e16\u754c\u5750\u6807 X\uff08m\uff09', 'world_goal_x', world.world_xyz_m?.[0] ?? '', 'number', {step: '0.001', readonly: 'readonly'}),
        input('\u4e16\u754c\u5750\u6807 Y\uff08m\uff09', 'world_goal_y', world.world_xyz_m?.[1] ?? '', 'number', {step: '0.001', readonly: 'readonly'}),
        input('\u4e16\u754c\u5750\u6807 Z\uff08m\uff09', 'world_goal_z', world.world_xyz_m?.[2] ?? '', 'number', {step: '0.001', readonly: 'readonly'}),
        input('\u70b9\u9009\u65f6\u523b\uff08s\uff09', 'world_goal_timestamp_s', world.timestamp_s ?? pixel.timestamp_s ?? '', 'number', {step: '0.001', readonly: 'readonly'}),
        input('\u5750\u6807\u6765\u6e90\u76f8\u673a', 'world_goal_camera', world.camera || pixel.camera || '', 'text', {maxlength: '160', readonly: 'readonly'}), worldStatus);
      main.append(worldBox);
      main.querySelector('[data-key="instruction"]').closest('label').classList.add('qc-instruction-field');
      const markers = node('div', 'qc-markers');
      [['nav_start','Nav_Start', '导航开始（秒）'], ['nav_stop','Nav_Stop', '导航结束（秒）']].forEach(([key, marker, label]) => {
        const box = node('label', 'qc-marker'); box.append(node('span', '', label));
        const time = document.createElement('input'); time.type = 'number'; time.step = '0.001'; time.min = '0'; time.dataset.key = key; time.value = segment[key] ?? segment.markers?.[marker] ?? '';
        const set = node('button', 'quiet', '取游标'); set.type = 'button'; set.onclick = () => { time.value = cursor().toFixed(3); segment[key] = Number(time.value); fillAutomaticLength(card,segment); markDirty(); };
        box.append(time, set); markers.append(box);
      });
      const taskDetails = disclosure('导航标注', main, markers); taskDetails.classList.add('qc-task-definition');
      const taskComplete = supportedTask(segment.task_type) && segment.instruction?.trim() &&
        Number.isFinite(segment.nav_start) && Number.isFinite(segment.nav_stop) && segment.nav_stop > segment.nav_start &&
        (segment.task_type !== 'ObjectNav' || Boolean(segment.category || segment.object_category));
      taskDetails.open = !taskComplete;
      const updateTaskSummary = () => {
        const task = main.querySelector('[data-key="task_type"]').value;
        const instruction = main.querySelector('[data-key="instruction"]').value.trim();
        const start = markers.querySelector('[data-key="nav_start"]').value, stop = markers.querySelector('[data-key="nav_stop"]').value;
        taskDetails.querySelector('summary').textContent = `导航标注${task ? ' · ' + task : ''}${start !== '' && stop !== '' ? ` · ${start}–${stop} 秒` : ''}${instruction ? ' · ' + instruction : ' · 填写任务、指令与起止时间'}`;
      };
      taskDetails.addEventListener('input', updateTaskSummary); taskDetails.addEventListener('change', updateTaskSummary);
      updateTaskSummary(); card.append(taskDetails);
      card.append(sharedEditor(card,segment));
      for (const [group, label] of [['coarse', '粗粒 TAG'], ['fine', '细 TAG']]) {
        const section = node('section', 'qc-tag-section'); section.append(node('h4', '', label), node('small', 'qc-hint', group === 'coarse' ? '前三项按轨迹自动生成。下方场景、窄道及遇见障碍物数量沿用原质检口径，可留空。' : '障碍物可跨类别多选，悬停查看示例。“无”须单独选择。'));
        const fields = node('div', 'qc-fields qc-tag-fields');
        tagSchema.fields.filter(def => def.group === group && !['robot_type','task_label'].includes(def.key)).forEach(def => {
          fields.append(def.key === 'obstacle_count' ? obstacleCountField(segment) : tagField(def, segment));
        });
        section.append(fields); card.append(section);
      }
      const syncTaskFields = () => {
        const objectNav = card.querySelector('[data-key="task_type"]').value === 'ObjectNav';
        const hasTarget = objectNav || card.__taskType === 'LocoManipulation';
        categoryPicker.hidden = !hasTarget;
        card.querySelector('[data-key="object_category"]').closest('label').hidden = !hasTarget || card.querySelector('[data-key="object_category_choice"]').value !== 'other';
        for (const key of ['pixel_goal_camera', 'pixel_goal_x', 'pixel_goal_y', 'pixel_goal_source', 'pixel_goal_confidence', 'world_goal_frame', 'world_goal_x', 'world_goal_y', 'world_goal_z', 'world_goal_timestamp_s', 'world_goal_camera']) {
          const control = card.querySelector(`[data-key="${key}"]`); if (control) control.closest('label').hidden = !objectNav;
        }
        const worldStatus = card.querySelector('.qc-world-goal-status'); if (worldStatus) worldStatus.hidden = !objectNav;
      };
      card.querySelectorAll('[data-key]').forEach(control => { control.oninput = () => {
        const key = control.dataset.key;
        if (key === 'object_category' || key === 'object_category_choice') Object.assign(segment, categoryFields(card));
        else if (key.startsWith('pixel_goal_')) Object.assign(segment, pixelFields(card));
        else if (key.startsWith('world_goal_')) return;
        else segment[key] = controlValue(control);
        if (key === 'nav_start' || key === 'nav_stop') {
          card.__sharedTrajectory=null;
          card.__lengthToken=Symbol();
          clearTimeout(card.__lengthTimer);
          automaticTrajectoryKeys.forEach(k=>{card.querySelector(`[data-tag-key="${k}"]`).value='';});
          card.__lengthTimer=setTimeout(()=>fillAutomaticLength(card,segment),400);
        }
        if (key === 'task_type') card.__taskType = segment.task_type;
        if (key === 'task_type' || key === 'object_category_choice') syncTaskFields();
      }; });
      syncTaskFields(); segRoot.append(card); fillAutomaticLength(card,segment);
    }); updateTagProgress();
  }
  document.addEventListener('vln:pixel-pick', event => {
    const detail = event.detail || {};
    if (busy) { status('标注正在保存，请完成后再点选目标像素', 'warning'); return; }
    if (!selectedId || !loaded || wholeTrajectory.status!=='ready' || !detail.camera || !Number.isFinite(detail.x) || !Number.isFinite(detail.y)) return;
    if (!(detail.kind === 'depth' || /depth/i.test(String(detail.camera))) || !/head/i.test(String(detail.camera))) { status('请在头部深度图中点击目标进行人工像素标注', 'warning'); return; }
    const t = Number(detail.t);
    const index = (documentData.segments || []).findIndex(segment => segment.task_type === 'ObjectNav' &&
      Number.isFinite(segment.nav_start) && Number.isFinite(segment.nav_stop) &&
      Number.isFinite(t) && t >= segment.nav_start && t <= segment.nav_stop) >= 0
      ? (documentData.segments || []).findIndex(segment => segment.task_type === 'ObjectNav' &&
        Number.isFinite(segment.nav_start) && Number.isFinite(segment.nav_stop) && t >= segment.nav_start && t <= segment.nav_stop)
      : (documentData.segments || []).findIndex(segment => segment.task_type === 'ObjectNav');
    if (index < 0) { status('请先添加 ObjectNav 任务段，再点选目标像素', 'warning'); return; }
    const segment = documentData.segments[index];
    const depthMissing = detail.depth_validation?.status === 'missing';
    const world = depthMissing ? null : detail.world || detail.world_point;
    const position = world?.position || world?.coordinates || world?.point || world || {};
    const wx = Number(position.x), wy = Number(position.y), wz = Number(position.z);
    const worldFrame = String(world?.world_frame || world?.frame_id || world?.frame || world?.coordinate_frame || '').trim();
    const worldXYZ = Array.isArray(world?.world_xyz_m) ? world.world_xyz_m.map(Number) : [wx, wy, wz];
    const hasWorld = Boolean(worldFrame) && worldXYZ.length === 3 && worldXYZ.every(Number.isFinite);
    const worldCoordinate = hasWorld ? {world_frame: worldFrame, coordinate_unit: 'meters', world_xyz_m: worldXYZ,
      source: 'human_depth_click', timestamp_s: Number.isFinite(t) ? t : null, camera: String(detail.camera)} : null;
    segment.pixel_goal = {camera: String(detail.camera), x: Math.round(detail.x), y: Math.round(detail.y),
      source: 'human', confidence: null, timestamp_s: Number.isFinite(t) ? t : null,
      image_width: Number.isFinite(detail.width) ? Math.round(detail.width) : null,
      image_height: Number.isFinite(detail.height) ? Math.round(detail.height) : null,
      sample_id: detail.sample_id ?? null, bag_timestamp_ns: detail.bag_timestamp_ns ?? null,
      header_timestamp_ns: detail.header_timestamp_ns ?? null, frame_id: detail.frame_id || '',
      coordinate_space: 'native_depth_pixels',
      ...(detail.depth_validation ? {depth_validation: structuredClone(detail.depth_validation)} : {}),
      ...(worldCoordinate ? {world_coordinate: worldCoordinate} : {})};
    // A fresh click replaces every previous point, including legacy world data.
    delete segment.world_coordinate;
    renderSegments(); markDirty();
    status(depthMissing
      ? `已记录任务段 ${index + 1} 的目标像素，原始深度缺失；请保存草稿。三维坐标待补充，可换帧点选同一目标。`
      : hasWorld
      ? `\u5df2\u8bb0\u5f55\u4efb\u52a1\u6bb5 ${index + 1} \u7684\u50cf\u7d20\u53ca\u4e16\u754c\u5750\u6807\uff1a(${worldXYZ.map(value => value.toFixed(3)).join(', ')}) ${worldFrame}`
      : `\u5df2\u8bb0\u5f55\u4efb\u52a1\u6bb5 ${index + 1} \u7684\u76ee\u6807\u50cf\u7d20\uff1b\u8f6c\u6362\u65f6\u5c06\u7528\u540c\u5e27\u6df1\u5ea6\u3001\u6807\u5b9a\u548c odom \u751f\u6210\u4e16\u754c\u5750\u6807`, depthMissing ? 'warning' : 'ready');
  });

  function renderVisibleReport(report) {
    const box = $('qc-visible-report'); box.replaceChildren();
    const state = report?.overall_status || report?.status;
    const pending = !report || ['queued', 'running'].includes(state);
    const automatic = Array.isArray(report?.checks) ? report.checks : [];
    const findings = automatic.filter(c => c.status !== 'pass');
    const manual = Array.isArray(report?.manual_checks) ? report.manual_checks.filter(c => c.status !== 'pass') : [];
    const failed = findings.filter(c => c.status === 'fail').length;
    const error = state === 'error' || Boolean(report?.scan_error);
    const title = pending ? '自动检查明细 · 检查中或等待报告'
      : error ? '自动检查明细 · 执行异常'
      : state === 'pass' ? (failed ? '自动检查明细 · 已人工复核（保留原始失败项）' : '自动检查明细 · 已通过')
      : `自动检查明细 · ${failed} 项失败，${findings.length-failed} 项待核查`;
    box.append(node('strong', '', title));
    box.style.borderLeft = `4px solid ${pending ? '#c68c27' : error || (failed && state !== 'pass') ? '#c43d3d' : '#21826e'}`;
    if (pending) { box.append(node('p', '', report ? '后台检查尚未完成，以下结果以完成后的报告为准。' : '尚未取得自动检查报告，请刷新重试。')); return; }
    const labels = {timestamp_sequence:'时间戳顺序',mcap_boundary:'MCAP 完整性',recording_closed:'录制封包',metadata:'录制元数据',mcap_summary:'MCAP 摘要',topic_index:'回放索引',image_decode_samples:'图像抽样检查',image_decode_sample:'图像解码',image_decode_topic:'图像话题解码',video_decode:'视频解码',timestamp_range:'录制时长',source_metadata_stable:'元数据一致性',source_files_stable:'原始包一致性',scan_execution:'检查程序执行'};
    const list = node('ul', '');
    for (const c of findings) {
      const item = node('li', '');
      const stateLabel = c.status === 'fail' ? '失败' : '待核查';
      item.append(node('strong', '', `${stateLabel} · ${labels[c.name] || c.label || c.name || '检查项'}${c.topic ? ' · '+c.topic : ''}`));
      let message = c.message || '报告未提供更多说明';
      if (c.name === 'timestamp_sequence' && Number.isFinite(c.out_of_tolerance))
        message = `超出乱序容差 ${c.tolerance_ms} 毫秒的消息有 ${c.out_of_tolerance} 条；最大落后 ${c.max_backstep_ms} 毫秒；重复时间戳 ${c.duplicate} 次。`;
      else if (c.name === 'timestamp_sequence' && Number.isFinite(c.nonmonotonic) && Number.isFinite(c.duplicate))
        message = `检测到 ${c.nonmonotonic} 次时间戳逆序、${c.duplicate} 次重复时间戳。逆序指后写入消息的时间早于前一条；它与轨迹形状检查是不同项目。`;
      item.append(node('p', '', message));
      const evidence = [];
      if (Number.isFinite(c.t)) evidence.push(`时间：${c.t.toFixed(3)} 秒`);
      if (c.file) evidence.push(`文件：${c.file}`);
      if (Number.isFinite(c.max_backstep_ms)) evidence.push(`最大逆序：${c.max_backstep_ms} 毫秒`);
      if (evidence.length) item.append(node('p', 'muted', evidence.join(' · ')));
      list.append(item);
    }
    if (report.scan_error) list.append(node('li', '', `执行错误：${report.scan_error}`));
    if (list.children.length) box.append(list);
    else box.append(node('p', '', automatic.length ? `已通过 ${automatic.length} 项自动检查。` : '报告没有提供具体检查项。'));
    const tolerated = automatic.filter(c => c.status === 'pass' && c.tolerated_reorders > 0);
    for (const c of tolerated) box.append(node('p', '', `本项通过 · ${c.topic}：${c.tolerated_reorders} 条微小时间乱序已容许，最大 ${c.max_backstep_ms} 毫秒，阈值 ≤ ${c.tolerance_ms} 毫秒。`));
    if (report.timestamp_policy) box.append(node('p', 'muted', `动态 TF 时间乱序容差：≤ ${report.timestamp_policy.tf_reorder_tolerance_ms} 毫秒；超过阈值仍不通过，重复时间戳及其他数据检查照常执行。`));
    if (failed) box.append(node('p', 'muted', '请核对上述具体项目；“轨迹检查正常”不代表这些自动检查已经通过。'));
    if (manual.length) {
      const details = node('details', ''); details.append(node('summary', '', `还需人工核查 ${manual.length} 项`));
      const items = node('ul', '');
      for (const c of manual) items.append(node('li', '', `${c.label || c.name}：${c.message || '需人工确认'}`));
      details.append(items);box.append(details);
    }
    const stamp = report.updated_at || report.created_at;
    box.append(node('p', 'muted', `${report.mode === 'full' ? '全量检查' : '抽样检查'}${stamp ? ' · 报告时间：'+new Date(stamp).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})+'（北京时间）' : ''}`));
  }

  function renderReport(report) {
    renderVisibleReport(report);
    currentReport = report; reportRevision = report?.report_revision || null;
    const state = report?.overall_status || report?.status;
    $('qc-auto-scan-state').textContent = report?.mode === 'full' ? '全量检查已完成' : '等待后台全量检查';
    if (!report) { status('等待后台检查，可先标注', 'warning'); return; }
    if (state === 'error' || report.scan_error) { status('后台检查异常，请刷新或联系管理员', 'error'); return; }
    if (state === 'running') { status('后台检查中，可先标注', 'warning'); return; }
    status(documentData.status === 'rejected' ? '质检不通过 · 数据无效，不转换' : documentData.status === 'approved' ? '已确认 · 转换进度见任务列表' : '待标注');
    fillOperator();
  }
  function renderVersions(data) { const root = $('qc-versions'); root.replaceChildren(); const versions = data.versions || []; if (!versions.length) { root.append(node('p', 'empty', '暂无归档版本')); return; } versions.forEach(v => { const row = node('div', 'qc-version'); row.append(node('strong', '', v.label || v.version_id), node('span', '', `${v.created_at || ''} · ${v.session_id || ''}`)); root.append(row); }); }
  async function loadAll(force = false, draftKey = null) {
    const nextId = new URL(location.href).searchParams.get('session');
    if (dirty && selectedId === nextId && !force) {
      sharedNotice.hidden = false; sharedNotice.textContent = '当前有未同步修改，未自动覆盖。“刷新质检”也会保留草稿；点击“保存草稿”同步给同事，需要放弃请使用“本机草稿与恢复”。'; return;
    }
    if (dirty && selectedId) persistDraft();
    if (selectedId !== nextId) segmentOrder = [];
    documentReadController?.abort();trajectoryTagCache.clear();const readController=documentReadController=new AbortController();readingDocument=true;
    renderVisibleReport(null);
    selectedId = nextId; const generation = ++loadGeneration; dirty = false; loaded = false; scanRunning = false; scanStamp = '';
    wholeTrajectoryController?.abort();wholeTrajectory={status:selectedId?'pending':'idle'};segRoot.replaceChildren();
    activeDraft = null; durableDraft = false; draftReportRevision = null; draftWriteKey = null; initiatedScan = null; draftConflict = false;
    conflictPanel.hidden=true;conflictSnapshot=null;
    sharedNotice.hidden = true; renderReviewNotes(null); setBusy(true);
    if (!selectedId) { readingDocument=false; status('等待选择录制'); setBusy(false); return; }
    void checkWholeTrajectory();
    status('正在加载', 'warning');
    try {
      const [doc, report, versions, auth] = await Promise.all([request(api('/qc/document'),{signal:readController.signal}), request(api('/qc/report'),{signal:readController.signal}).catch(() => null), Promise.resolve({versions: []}), Promise.resolve({}), loadObjectCategories(), loadTagSchema()]);
      if (generation !== loadGeneration) return;
      csrfToken = doc.csrf_token || auth.csrf_token || '';
      if(!csrfToken){const legacy=await request(api('/annotation'),{signal:readController.signal});if(generation!==loadGeneration)return;csrfToken=legacy.csrf_token||'';}
      documentData = doc.document || doc; docVersion = doc.version ?? documentData.version ?? 0;
      const serverVersion = docVersion, candidates = localDrafts();
      const draft = draftKey ? candidates.find(value => value.key === draftKey) : candidates[0];
      if (draft) {
        activeDraft = draft; documentData = structuredClone(draft.document); docVersion = draft.version; dirty = true;
        durableDraft = draft.durable; draftReportRevision = draft.report_revision;
        sharedNotice.hidden = false;
        const latestReport = (report?.report || report)?.report_revision || null;
        const conflict = serverVersion !== docVersion || latestReport !== draftReportRevision;
        draftConflict = conflict;
        sharedNotice.textContent = `已恢复本机草稿，尚未同步给同事。${conflict ? `服务器已有更新（服务器 v${serverVersion}，草稿基于 v${docVersion}），提交仍会检查版本冲突；请先下载备份，再核对最新内容。` : ''}${candidates.length > 1 ? '有多个本机草稿，可在“本机草稿与恢复”中选择。' : ''}`;
      }
      documentData.segments ||= [];
      if (!documentData.segments.length) documentData.segments.push({id: `segment-${newDraftId()}`, task_type: '', quality: 'pending', tags: {}});
      loaded = true;
      $('qc-author').value = documentData.operator || documentData.author || '';
      $('qc-status').value = documentData.status || 'draft';
      $('qc-doc-meta').textContent = `${dirty ? '未保存修改 · 基于' : '版本'} v${docVersion}`;
      renderReviewNotes(documentData); renderSegments(); renderReport(report && (report.report || report)); renderVersions(versions); fillOperator();
      if (dirty) draftMeta(); renderDraftTools();
    } catch (error) { if (generation === loadGeneration) status(`质检接口不可用：${error.message}`, 'error'); }
    finally { if (generation === loadGeneration) { readingDocument=false;setBusy(false); pollScan();if(draftConflict)void openVersionConflict(); } }
  }
  function renderScanJob(result) {
    const state = result.job?.status;
    scanRunning = ['queued', 'pending', 'running'].includes(state);
    if (scanRunning) {
      const label = state === 'running' ? '后台全量检查中，可继续查看画面和填写任务' : '全量检查已排队，后台自动执行，无需重复点击';
      $('qc-auto-scan-state').textContent = label; status(label, 'warning');
    }
    else if (['failed', 'error'].includes(state)) {
      if (result.report) renderReport(result.report);
      const label = `后台检查异常：${result.job.error || '请重新全量检查'}`;
      $('qc-auto-scan-state').textContent = label; status(label, 'error');
    }
    else if (result.report) {
      renderReport(result.report);
      // A user-requested scan may replace the report underneath their own draft.
      // Only adopt that exact scan's saved revision. Never rebase a colleague's
      // later report, another job, a restored tab, or the document CAS version.
      const jobId = result.job?.id || result.job?.job_id;
      // First automatic completion may arrive while a person is filling a
      // draft. Follow only its exact unreviewed report and known predecessor;
      // never advance the document version or adopt another person's review.
      const job = result.job || {}, report = result.report;
      const automaticResult = job.trigger === 'automatic' && job.automatic === true &&
        ['succeeded', 'completed'].includes(state) && jobId && report.scan_job_id === jobId &&
        job.report_revision === report.report_revision && !report.reviewed_by && !report.reviewed_at &&
        Object.hasOwn(job, 'previous_report_revision');
      if (dirty && automaticResult && [job.previous_report_revision, job.running_report_revision].includes(draftReportRevision)) {
        draftReportRevision = reportRevision; persistDraft();
      }
      if (initiatedScan?.id === jobId && initiatedScan.sessionId === selectedId && initiatedScan.reviewerId === reviewerId && ['succeeded', 'completed'].includes(state)) {
        if (result.report.scan_job_id === jobId && result.job.report_revision && result.job.report_revision === result.report.report_revision) {
          if (dirty) { draftReportRevision = reportRevision; persistDraft(); }
        }
        initiatedScan = null;
      }
    }
  }
  async function pollScan() {
    if (!selectedId || scanPollBusy || busy || !loaded) return;
    const sessionId = selectedId; scanPollBusy = true;
    try { const result = await request(`/api/qc/scans/${encodeURIComponent(sessionId)}`); if (sessionId !== selectedId || busy) return; const nextStamp = JSON.stringify([result.job?.id, result.job?.job_id, result.job?.status, result.job?.updated_at, result.report?.created_at, result.report?.report_revision]); if (nextStamp === scanStamp) return; scanStamp = nextStamp; const wasRunning = scanRunning; renderScanJob(result); if (wasRunning && !scanRunning) sharedChanged(); setBusy(false); }
    catch (_) { /* Legacy standalone servers need not provide asynchronous scans. */ }
    finally { scanPollBusy = false; }
  }
  async function scan(mode) { if (!selectedId || busy || scanRunning) return; setBusy(true); status(mode === 'full' ? '正在提交全量检查' : '正在提交快速检查', 'warning'); try { const result = await request(api('/qc/scan'), {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Annotation-Token': csrfToken}, body: JSON.stringify({mode})}); if (result.job) { initiatedScan = {id: result.job.id || result.job.job_id, sessionId: selectedId, reviewerId}; renderScanJob(result); } else renderReport(result.report || result); sharedChanged(); } catch (error) { status(`检查提交失败：${error.message}`, 'error'); } finally { setBusy(false); } }
  function collect() {
    documentData.operator = $('qc-author').value.trim(); documentData.status = $('qc-status').value;
    documentData.tag_schema_version = tagSchema?.version;
    // Cards can be placed first for editing without changing export order.
    const cards = new Map([...segRoot.querySelectorAll('.qc-segment')].map(card => [card.dataset.segmentId, card]));
    documentData.segments = documentData.segments.map(segment => {
      const item = structuredClone(segment), card = cards.get(segment.id);
      if (!card) return item;
      card.querySelectorAll('[data-key]').forEach(control => { if (control.dataset.key !== 'object_category_choice' && !control.dataset.key.startsWith('pixel_goal_') && !control.dataset.key.startsWith('world_goal_')) item[control.dataset.key] = controlValue(control); });
      Object.assign(item, categoryFields(card), pixelFields(card)); item.tags = readTags(card, item.tags || {});
      item.shared_review = card.__readShared();
      delete item._local_shared_rows;
      if ((item.task_type === 'PointNav' || item.task_type === 'ObjectNav') && !String(item.tags.task_label || '').trim()) item.tags.task_label = item.task_type;
      item.narrow_passage = item.tags.narrow_passage; item.cross_room = item.tags.cross_room;
      item.lighting = item.tags.lighting; item.brightness = item.tags.brightness;
      item.markers = {...(item.markers || {}), Nav_Start: item.nav_start, Nav_Stop: item.nav_stop};
      return item;
    }); return documentData;
  }
  function acceptSaved(result, fallback) {
    docVersion = result.version; documentData = result.document || fallback;
    removeDraftBranch(activeDraft); activeDraft = null; durableDraft = false; draftReportRevision = null; draftWriteKey = null;
    dirty = false; draftConflict = false; sharedNotice.hidden = true; renderDraftTools();
    renderReviewNotes(documentData); $('qc-status').value = documentData.status;
    $('qc-doc-meta').textContent = `已保存 · v${docVersion}`;
  }
  async function save() {
    if (!selectedId || busy || !loaded || wholeTrajectory.status!=='ready') return;
    for (const card of segRoot.querySelectorAll('.qc-segment')) {
      const issue = card.__sharedIssue?.(true); if(issue){status(issue,'warning');return;}
    }
    markDirty();
    const data = structuredClone(collect()); data.status = 'draft'; data.segments.forEach(segment => { segment.status = 'draft'; });
    try {
      setBusy(true);
      const result = await request(api('/qc/document'), {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Annotation-Token': csrfToken}, body: JSON.stringify({expected_version: docVersion, document: data})});
      acceptSaved(result, data); status('草稿已同步'); sharedChanged();
    } catch (error) { persistDraft(); status(`保存失败（本地修改保留）：${error.message}`, 'error');if(error.status===409){draftConflict=true;await openVersionConflict();} }
    finally { setBusy(false); }
  }
  function completionIssue(data, reviewer) {
    if (!data.segments.length) return '请先添加至少一个实际导航任务段，填写 Nav_Start / Nav_Stop；空标注不能完成质检';
    if (data.segments.some(segment => !supportedTask(segment.task_type))) return '请选择有采集协议或质检证据支持的任务类别';
    if (data.segments.some(segment => segment.task_type === 'ObjectNav' && !segment.category)) return 'ObjectNav 需要一个目标类别以生成训练标签；请选择类别或在“其他”填写名称';
    if (!data.operator || !reviewer) return '请填写标注员姓名后再确认';
    if (scanRunning || currentReport?.overall_status === 'running') return '全量检查仍在运行，请等检查完成后再确认';
    if (!currentReport || currentReport.mode !== 'full' || !reportRevision) return '后台正在安排全量检查；请等待有效报告，可先保存草稿';
    if (currentReport.overall_status === 'error' || currentReport.scan_error) return '自动检查异常，请查看错误信息并重新全量检查；草稿会保留';
    if (!currentReport.checks?.length) return '后台尚未生成完整检查结果，请稍候；可先保存草稿';
    const hardChecks = new Set(['source_files', 'mcap_boundary', 'recording_closed', 'mcap_summary', 'source_metadata_stable', 'source_files_stable']);
    const technicalFailure = currentReport.checks.find(item => hardChecks.has(item.name || item.id || item.key) && !['pass', 'passed'].includes(item.status));
    if (technicalFailure) return `原始录制当前无法安全转换：${technicalFailure.message || technicalFailure.label || technicalFailure.id}；请处理后重新全量检查`;
    // The server decides technical blockers from the full report. Warnings and
    // soft failures remain visible evidence, not additional checkbox gates.
    const duration = currentReport.duration_s;
    if (!Number.isFinite(duration) || duration <= 0) return '录制时长不可用，请刷新或重新运行全量检查';
    for (let index = 0; index < data.segments.length; index++) {
      const segment = data.segments[index], prefix = `任务段 ${index + 1}：`;
      const editor = [...segRoot.querySelectorAll('.qc-segment')].find(c=>c.dataset.segmentId===segment.id);
      const sharedIssue = editor?.__sharedIssue(); if(sharedIssue)return prefix + sharedIssue;
      if (!segment.instruction?.trim()) return prefix + '请填写任务指令';
      const missing = tagSchema.fields.find(def => !tagFilled(def, segment.tags?.[def.key], segment.tags));
      if (missing) {
        const card=[...segRoot.querySelectorAll('.qc-segment')].find(c=>c.dataset.segmentId===segment.id);
        if(automaticTrajectoryKeys.includes(missing.key)&&card?.dataset.trajectoryError)return prefix+card.dataset.trajectoryError;
        return prefix + '请完成必填 TAG：' + missing.label;
      }
      const start = segment.nav_start, stop = segment.nav_stop;
      if (!Number.isFinite(start) || !Number.isFinite(stop) || start < 0 || stop <= start || stop > duration + 0.001) return prefix + '请填写录制时长内有效的 Nav_Start / Nav_Stop，导航结束须晚于开始';
    }
    return '';
  }
  async function reject() {
    if (!selectedId || busy || !loaded) return;
    const reviewer = $('qc-author').value.trim();
    if (!reviewer) { status('请填写标注员姓名', 'warning'); $('qc-author').focus(); return; }
    const session = selectedId, version = docVersion;
    const reason = await rejectionDialog(documentData);
    if (!reason) return;
    if (session !== selectedId || version !== docVersion || busy || !loaded) {
      status('数据已更新，请重新检查后填写不通过原因。', 'warning'); return;
    }
    try {
      setBusy(true);
      const result = await request(api('/qc/reject'), {method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Annotation-Token': csrfToken},
        body: JSON.stringify({expected_version: docVersion, ...(segRoot.querySelector('.qc-segment') ? {document:collect()}:{}), reviewer, confirm: true, ...reason})});
      acceptSaved(result, documentData); renderSegments();
      status('质检不通过 · 数据无效，不进行转换', 'warning'); sharedChanged();
    } catch (error) { status(`标记失败：${error.message}`, 'error');if(error.status===409){draftConflict=true;await openVersionConflict();} }
    finally { setBusy(false); }
  }
  function rejectionDialog(current) {
    return new Promise(resolve => {
      const dialog = node('dialog', 'qc-rejection-dialog'); dialog.id = 'qc-rejection-dialog';
      dialog.setAttribute('aria-labelledby', 'qc-rejection-title');
      const form = node('form');
      const title = node('h3', '', '填写质检不通过原因'); title.id = 'qc-rejection-title';
      const intro = node('p', 'muted', '请按实际检查结果选择，可多选。提交后该录制不再转换，原始数据保留。');
      const fieldset = node('fieldset'); fieldset.append(node('legend', '', '不通过原因（至少一项）'));
      const inputs = [];
      for (const [key, label] of Object.entries(rejectionReasons)) {
        const line = node('label', 'qc-rejection-choice'), input = document.createElement('input');
        input.type = 'checkbox'; input.name = 'rejection_reasons'; input.value = key;
        input.checked = (current.rejection_reasons || []).includes(key);
        line.append(input, node('span', '', label)); fieldset.append(line); inputs.push(input);
      }
      const noteLabel = node('label', 'qc-rejection-note', '补充说明（选择“其他原因”或“原因待复核”时必填）');
      const note = document.createElement('textarea'); note.id = 'qc-rejection-note'; note.rows = 3; note.maxLength = 2000;
      note.value = current.rejection_note || ''; note.placeholder = '请描述具体问题，可补充发生的时间点'; noteLabel.append(note);
      const error = node('p', 'qc-rejection-error'); error.setAttribute('role', 'alert');
      form.addEventListener('input', () => { error.textContent = ''; });
      const actions = node('div', 'qc-actions'), cancel = node('button', 'quiet', '取消'), submit = node('button', 'qc-reject-button', '确认不通过');
      cancel.type = 'button'; submit.type = 'submit'; actions.append(cancel, submit);
      let result = null;
      cancel.onclick = () => dialog.close();
      form.onsubmit = event => {
        event.preventDefault();
        const chosen = inputs.filter(input => input.checked).map(input => input.value);
        if (!chosen.length) { error.textContent = '请至少选择一项原因'; inputs[0].focus(); return; }
        if (chosen.some(key => key === 'other' || key === 'needs_review') && !note.value.trim()) {
          error.textContent = '请填写具体说明'; note.focus(); return;
        }
        result = {rejection_reasons: chosen, rejection_note: note.value.trim()}; dialog.close();
      };
      dialog.addEventListener('close', () => { dialog.remove(); resolve(result); }, {once: true});
      form.append(title, intro, fieldset, noteLabel, error, actions); dialog.append(form); document.body.append(dialog);
      dialog.showModal(); inputs[0].focus();
    });
  }
  async function complete() {
    if (!selectedId || busy || !loaded) return;
    if(wholeTrajectory.status!=='ready'){status('请先完成整条轨迹检查；轨迹有问题的数据请标记质检不通过。','warning');return;}
    const data = structuredClone(collect()), reviewer = (data.operator || '').trim();
    const issue = completionIssue(data, reviewer);
    if (issue) {
      status(issue, 'warning');
      for (const card of segRoot.querySelectorAll('.qc-segment')) {
        const segment = data.segments.find(item => item.id === card.dataset.segmentId);
        if (!segment) continue;
        const basicKey = !supportedTask(segment.task_type) ? 'task_type' : segment.task_type === 'ObjectNav' && !segment.category ? 'object_category_choice' : !segment.instruction?.trim() ? 'instruction' : null;
        if (basicKey) { card.querySelector('.qc-task-definition').open = true; card.querySelector(`[data-key="${basicKey}"]`)?.focus(); break; }
        const tags = readTags(card), missing = tagSchema.fields.find(def => !tagFilled(def, tags[def.key], tags));
        if (missing) {
          const custom = missing.custom_key && tags[missing.key]?.includes('other') && !tags[missing.custom_key]?.trim();
          const control = card.querySelector(custom ? `[data-tag-custom="${missing.custom_key}"]` : `[data-tag-field="${missing.key}"] input:not([hidden]), [data-tag-field="${missing.key}"] select`);
          control?.setAttribute('aria-invalid', 'true'); control?.focus(); break;
        }
      } return;
    }
    markDirty();
    try {
      setBusy(true); status('正在提交人工复核与转换申请', 'warning');
      const result = await request(api('/qc/complete'), {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Annotation-Token': csrfToken}, body: JSON.stringify({expected_version: docVersion, report_revision: draftReportRevision, reviewer, document: data, confirm: true})});
      if (result.qc_completed !== true) throw new Error('服务未确认质检完成，请刷新核对；不会自动改用旧审核接口');
      acceptSaved(result, data); renderSegments(); renderReport(result.report);
      const conversionState = result.workflow?.status || result.workflow?.conversion?.status;
      status(conversionState === 'blocked' ? '质检已保存，转换暂缓。' + (result.workflow?.reason || '请查看任务列表中的准入条件。') : ['failed','error'].includes(conversionState) ? '质检完成，转换失败；请查看转换详情' : '质检完成；Episode 转换由后台自动处理', 'ready');
      sharedChanged();
    } catch (error) { draftConflict = error.status===409; persistDraft(); status(`提交未完成（本地修改保留）：${error.message}`, 'error');if(draftConflict)await openVersionConflict(); }
    finally { setBusy(false); }
  }
  async function publish() { const label = $('qc-version-label').value.trim(); if (!label) { status('请填写版本标签', 'warning'); return; } try { setBusy(true); const result = await request(api('/qc/versions'), {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Annotation-Token': csrfToken}, body: JSON.stringify({label})}); renderVersions(result); status('数据集版本已生成', 'ready'); } catch (error) { status(`归档未生成：${error.message}`, 'error'); } finally { setBusy(false); } }
  $('qc-add-segment').onclick = () => {
    if(wholeTrajectory.status!=='ready'||busy||!loaded)return;
    collect(); documentData.segments ||= [];
    const segment = {id: `segment-${newDraftId()}`, task_type: '', quality: 'pending', nav_start: cursor(), tags: {}};
    documentData.segments.push(segment); renderSegments(segment.id); markDirty();
    const card = segRoot.querySelector('.qc-segment');
    card?.scrollIntoView({block: 'start', behavior: 'smooth'});
    card?.querySelector('[data-key="task_type"]')?.focus({preventScroll: true});
  };
  $('qc-scan-sample').onclick = () => scan('sampled'); $('qc-scan-full').onclick = () => scan('full'); $('qc-reload').onclick = () => loadAll(true); $('qc-save').onclick = save; $('qc-approve').onclick = complete; $('qc-reject').onclick = reject; $('qc-publish').onclick = publish;
  $('qc-whole-retry').onclick=()=>checkWholeTrajectory();
  $('qc-whole-reject').onclick=reject;
  restoreDraftButton.onclick = () => { const key = draftPicker.value; loadAll(true, key); };
  exportDraftButton.onclick = () => {
    persistDraft(); if (!activeDraft) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(activeDraft, null, 2)], {type: 'application/json'}));
    const link = document.createElement('a'); link.href = url; link.download = `qc-draft-${selectedId}.json`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  discardDraftButton.onclick = () => {
    if (!activeDraft || !confirm('仅删除当前本机草稿及其旧备份，并重新加载；不会删除服务器草稿。确定放弃？')) return;
    removeDraftBranch(activeDraft); activeDraft = null; dirty = false; loadAll(true);
  };
  $('qc-history').onclick = async () => { const root = $('qc-history-list'); root.hidden = !root.hidden; if (root.hidden) return; try { const result = await request(api('/qc/history')); root.replaceChildren(...(result.history || []).map(h => node('p', '', `v${h.version} · ${h.status || ''} · ${h.updated_at || ''}`))); } catch (error) { root.append(node('p', 'qc-error', error.message)); } };
  window.VLNQC = {
    canSwitch(id) { if (id === selectedId) return true; if (busy && !readingDocument) { status('请等待当前检查或保存完成后再切换录制', 'warning'); return false; } return !dirty || persistDraft() || confirm('浏览器无法保存草稿，切换后仅本页保留，关闭页面可能丢失。建议先保存到服务器，仍要切换？'); },
    isDirty() { return dirty || [...drafts.values()].some(value => !value.durable); },
    setOperator(member, explicit = true) {
      if (explicit && busy) { status('请等待当前加载或提交完成后再切换姓名', 'warning'); return false; }
      const nextReviewer = member?.id || '';
      operatorName = member?.name || '';
      if (!explicit) { fillOperator(); return; }
      if (nextReviewer === reviewerId) { fillOperator(true); if (loaded) markDirty(); return; }
      if (dirty) persistDraft();
      const unassigned = !reviewerId && dirty, previous = activeDraft;
      reviewerId = nextReviewer; draftWriteKey = null;
      if (unassigned) {
        activeDraft = null; fillOperator(true); persistDraft();
        if (durableDraft) removeDraftBranch(previous);
      } else {
        dirty = false; activeDraft = null;
        if (loaded) loadAll(true); else { ++loadGeneration; loadAll(true); }
      }
    },
    sharedUpdate(row) {
      if (!row || row.session_id !== selectedId || busy || !loaded) return;
      const remoteVersion = Number(row.document_version ?? row.doc_version ?? row.document?.version);
      const remoteReportStamp = String(row.report_updated_at || row.report?.updated_at || row.report_status || '');
      const newer = Number.isFinite(remoteVersion) && remoteVersion !== docVersion;
      if (newer || (reportStamp && remoteReportStamp && remoteReportStamp !== reportStamp)) {
        draftConflict = dirty; renderDraftTools();
        sharedNotice.hidden = false;
        sharedNotice.textContent = `同事已更新此条质检结果${newer ? `（服务器 v${remoteVersion}，本页 v${docVersion}）` : ''}。${dirty ? '本地未保存修改已保留；保存会检查版本冲突。' : '点击“刷新质检”查看最新结果。'}`;
      }
      reportStamp = remoteReportStamp;
    }
  };
  window.addEventListener('beforeunload', event => {
    if (dirty) persistDraft();
    if ([...drafts.values()].some(value => !value.durable)) { event.preventDefault(); event.returnValue = ''; }
  });
  window.addEventListener('pagehide', persistDraft);
  document.addEventListener('visibilitychange', () => { if (document.hidden) persistDraft(); });
  window.addEventListener('storage', event => {
    if (!event.key?.startsWith(draftGroup()) || !loaded) return;
    // Never auto-replace a form with another tab's edits.
    if (event.newValue) { sharedNotice.hidden = false; sharedNotice.textContent = '其他标签页更新了本机草稿；当前编辑保留，可在“本机草稿与恢复”中选择。'; }
    else if (drafts.get(event.key)?.durable) drafts.delete(event.key);
    renderDraftTools();
  });
  setInterval(() => { if (!document.hidden) pollScan(); }, 5000);
  let last = location.search; setInterval(() => { if (location.search !== last) { last = location.search; reportStamp = ''; loadAll(); } }, 500); loadAll();
})();
