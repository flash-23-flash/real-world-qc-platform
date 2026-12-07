'use strict';
(() => {
  const $ = (id, root = document) => root.getElementById(id);
  const node = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const compact = document.body.classList.contains('qc-only-platform');
  const disclosure = (label, ...children) => { const box = node('details', 'qc-disclosure'); box.append(node('summary', '', label), ...children); return box; };
  const panel = document.createElement('section');
  panel.id = 'qc-workbench'; panel.className = 'panel qc-workbench qc-label-mode';
  panel.innerHTML = `
    <div class="panel-head"><div><h2>任务与 TAG 标注 <span id="qc-gate" class="pill">等待选择录制</span></h2><p>\u586b\u5199\u53ef\u89c1 12 \u9879 TAG\uff08\u4efb\u52a1\u7c7b\u578b\u7531\u5bfc\u822a\u7c7b\u578b\u81ea\u52a8\u5e26\u5165\uff09\uff0c\u5b8c\u6210\u540e\u76f4\u63a5\u786e\u8ba4\u5e76\u8f6c\u6362\u3002</p></div><button id="qc-reload" class="quiet">刷新</button></div>
    <section class="qc-card qc-segment-card">
      <div class="qc-subhead"><span class="qc-hint">每个导航任务独立标注；时间可取回放游标。</span><button id="qc-add-segment" class="quiet">＋ 添加任务</button></div>
      <div id="qc-segments"></div>
      <div class="qc-submit-actions qc-actions"><label class="qc-operator">标注员<input id="qc-author" maxlength="128" placeholder="左侧选择本人或填写姓名"></label><span id="qc-doc-meta" class="muted">未保存</span><span id="qc-tag-progress" class="qc-tag-progress"></span><button id="qc-save" class="quiet">保存草稿</button><button id="qc-approve" class="primary">确认并转换</button></div>
      <div id="qc-form-message" role="status" hidden></div>
    </section>
    <div id="qc-background-tools" hidden><select id="qc-status"><option value="draft">草稿</option><option value="approved">审核通过</option></select><div id="qc-auto-scan-state"></div><div id="qc-report"></div><button id="qc-scan-sample"></button><button id="qc-scan-full"></button><button id="qc-history"></button><div id="qc-history-list" hidden></div><input id="qc-version-label"><button id="qc-publish"></button><div id="qc-versions"></div></div>`;
  const anchor = $('annotation-panel'); if (anchor) anchor.insertAdjacentElement('afterend', panel);
  const sharedNotice = node('div', 'qc-shared-notice');
  sharedNotice.id = 'qc-shared-notice'; sharedNotice.hidden = true; sharedNotice.setAttribute('role', 'status');
  panel.querySelector('.panel-head').insertAdjacentElement('afterend', sharedNotice);
  const reviewNotes = node('section', 'qc-review-notes'); reviewNotes.hidden = true;
  const reviewNotesBody = node('p', 'qc-review-notes-body');
  reviewNotes.append(reviewNotesBody); $('qc-background-tools').append(reviewNotes);
  const segRoot = $('qc-segments');
  let selectedId = null, docVersion = 0, documentData = {segments: []}, busy = false, csrfToken = '', reportRevision = null;
  let currentReport = null, tagSchema = null, draftConflict = false, segmentOrder = [];
  let initiatedScan = null;
  let dirty = false, loadGeneration = 0, operatorName = '', reportStamp = '', loaded = false, scanRunning = false, scanPollBusy = false, scanStamp = '';
  // Local recovery never submits or approves a document. Keep the original
  // server revisions so a restored draft cannot overwrite a colleague's work.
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
    if (event.target.matches('[data-key], [data-tag-key], [data-tag-choice], [data-tag-custom], [data-obstacle-count], #qc-author, #qc-status')) { markDirty(); updateTagProgress(); }
  };
  panel.addEventListener('input', edited); panel.addEventListener('change', edited);
  const api = suffix => `/api/timeline/${encodeURIComponent(selectedId)}${suffix}`;
  async function request(url, options = {}) { const response = await fetch(url, {cache: 'no-store', ...options}); let body = {}; try { body = await response.json(); } catch (_) {} if (!response.ok) throw new Error(body.error || body.message || `HTTP ${response.status}`); return body; }
  function status(text, cls = '') {
    const badge = $('qc-gate'); if (badge) { badge.textContent = text; badge.className = `pill ${cls}`; }
    const message = $('qc-form-message'); message.textContent = text; message.className = cls; message.hidden = !['error', 'warning'].includes(cls);
  }
  function setBusy(value) { busy = value; panel.querySelectorAll('button,input,select,textarea').forEach(control => { control.disabled = value || !selectedId || !loaded; }); if (!value) $('qc-reload').disabled = false; if (scanRunning) ['qc-scan-sample', 'qc-scan-full'].forEach(id => { $(id).disabled = true; }); }
  function cursor() { const value = Number($('jump-time')?.value); return Number.isFinite(value) ? value : 0; }
  function input(label, key, value, type = 'text', attrs = {}) { const wrap = node('label', 'qc-field'); wrap.append(node('span', '', label)); const c = document.createElement(type === 'textarea' ? 'textarea' : 'input'); if (type !== 'textarea') c.type = type; c.dataset.key = key; c.value = value ?? ''; Object.entries(attrs).forEach(([k, v]) => c.setAttribute(k, v)); wrap.append(c); return wrap; }
  function select(label, key, value, choices) { const wrap = node('label', 'qc-field'); wrap.append(node('span', '', label)); const c = document.createElement('select'); c.dataset.key = key; choices.forEach(([v, t]) => { const o = document.createElement('option'); o.value = v; o.textContent = t; c.append(o); }); c.value = value || choices[0][0]; wrap.append(c); return wrap; }
  function checkbox(label, key, value) { const wrap = node('label', 'qc-check'); const c = document.createElement('input'); c.type = 'checkbox'; c.dataset.key = key; c.checked = value === true; c.indeterminate = value == null; wrap.append(c, node('span', '', label)); return wrap; }
  function controlValue(control) { return control.type === 'checkbox' ? (control.indeterminate ? null : control.checked) : control.type === 'number' ? (control.value === '' ? null : Number(control.value)) : control.value; }
  const tasks = [['', '请选择导航任务'], ['ObjectNav','ObjectNav 物体导航'],['PointNav','PointNav 点导航']];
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
      'header_timestamp_ns', 'frame_id', 'coordinate_space']) {
      if (previous[key] != null) previousMetadata[key] = previous[key];
    }
    const point = hasPoint ? {camera, x: Math.round(x), y: Math.round(y), source: source || 'human',
      confidence: Number.isFinite(confidence) ? confidence : null, timestamp_s: timestamp,
      ...previousMetadata, ...(card.__worldGoal?.world_frame && Array.isArray(card.__worldGoal?.world_xyz_m)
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
    const notes = typeof document?.notes === 'string' ? document.notes.trim() : '';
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
    const schema = (profile.profile || profile).annotation_tag_schema;
    if (schema?.version !== 1 || !Array.isArray(schema.fields) || schema.fields.length !== 13) throw new Error('TAG 规则未同步，请刷新页面后重试');
    tagSchema = schema;
  }
  const tagValue = (segment, def) => segment.tags?.[def.key] ?? null;
  const tagFilled = (def, value, tags = {}) => {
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
    caption.append(node('b', 'qc-required', '*')); wrap.append(caption);
    const value = tagValue(segment, def);
    if (multi) {
      const choices = node('div', 'qc-tag-options');
      def.options.forEach(option => {
        const label = node('label', 'qc-tag-option'), control = document.createElement('input');
        control.type = 'checkbox'; control.value = option.value; control.dataset.tagChoice = def.key;
        control.checked = Array.isArray(value) && value.includes(option.value);
        control.addEventListener('change', () => {
          if (control.checked) choices.querySelectorAll('input').forEach(other => { if ((control.value === 'none' || other.value === 'none') && other !== control) other.checked = false; });
          const custom = wrap.querySelector('[data-tag-custom]'); if (custom) custom.hidden = ![...choices.querySelectorAll('input:checked')].some(item => item.value === 'other');
        });
        label.append(control, node('span', '', option.label)); choices.append(label);
      });
      wrap.append(choices);
      if (def.custom_key) {
        const custom = document.createElement('input'); custom.type = 'text'; custom.dataset.tagCustom = def.custom_key;
        custom.value = segment.tags?.[def.custom_key] || ''; custom.maxLength = 512; custom.placeholder = '请填写特殊物体名称';
        custom.hidden = !Array.isArray(value) || !value.includes('other'); wrap.append(custom);
      }
    } else {
      const control = document.createElement(def.input === 'text' ? 'input' : 'select');
      control.dataset.tagKey = def.key; control.required = true;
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
    caption.append(node('b', 'qc-required', '*')); wrap.append(caption);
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
        if (task === 'PointNav' || task === 'ObjectNav') tags[def.key] = task;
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
    const visibleFields = tagSchema.fields.filter(def => def.key !== 'task_label');
    const cards = [...segRoot.querySelectorAll('.qc-segment')]; let done = 0;
    cards.forEach(card => { const tags = readTags(card); visibleFields.forEach(def => { if (tagFilled(def, tags[def.key], tags)) done++; }); });
    $('qc-tag-progress').textContent = `TAG ${done} / ${cards.length * visibleFields.length} \u00b7 \u4efb\u52a1\u7c7b\u578b\u7531\u5bfc\u822a\u7c7b\u578b\u81ea\u52a8\u5e26\u5165`;
    panel.querySelectorAll('[aria-invalid="true"]').forEach(control => { if (control.value?.trim()) control.removeAttribute('aria-invalid'); });
  }
  function renderSegments(firstSegmentId = null) {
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
      const world = pixel.world_coordinate || segment.world_coordinate || {};
      card.__pixelGoal = pixel;
      card.__worldGoal = world;
      main.append(input('\u76ee\u6807\u50cf\u7d20\u76f8\u673a\uff08\u70b9\u51fb RGB \u56fe\u50cf\u81ea\u52a8\u586b\u5199\uff09', 'pixel_goal_camera', pixel.camera, 'text', {maxlength: '160', readonly: 'readonly'}),
        input('\u76ee\u6807\u50cf\u7d20 X', 'pixel_goal_x', pixel.x ?? '', 'number', {min: '0', step: '1', readonly: 'readonly'}),
        input('\u76ee\u6807\u50cf\u7d20 Y', 'pixel_goal_y', pixel.y ?? '', 'number', {min: '0', step: '1', readonly: 'readonly'}),
        select('\u50cf\u7d20\u6807\u6ce8\u6765\u6e90', 'pixel_goal_source', pixel.source || '', [['', '\u672a\u6807\u6ce8'], ['human', '\u4eba\u5de5\u70b9\u9009'], ['ai', 'AI \u5efa\u8bae\uff08\u5f85\u786e\u8ba4\uff09']]),
        input('AI \u7f6e\u4fe1\u5ea6\uff08\u9009\u586b\uff09', 'pixel_goal_confidence', pixel.confidence ?? '', 'number', {min: '0', max: '1', step: '0.01'}));
      const worldBox = node('div', 'qc-world-goal-fields');
      const worldPosition = world.position || world.coordinates || world.point || world;
      const worldFrame = world.world_frame || world.frame_id || world.frame || world.coordinate_frame || '';
      const worldValid = Boolean(worldFrame) && Array.isArray(world.world_xyz_m) && world.world_xyz_m.length === 3 && world.world_xyz_m.every(value => Number.isFinite(Number(value)));
      const worldStatus = node('small', 'qc-world-goal-status', worldValid ? `\u5df2\u8bb0\u5f55\u4e16\u754c\u5750\u6807\uff08${worldFrame}\uff09` : '\u70b9\u51fb RGB \u56fe\u50cf\u540e\uff0c\u8f6c\u6362\u65f6\u7528\u540c\u5e27\u6df1\u5ea6\u3001\u6807\u5b9a\u548c odom \u751f\u6210\u4e16\u754c\u5750\u6807');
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
        const set = node('button', 'quiet', '取游标'); set.type = 'button'; set.onclick = () => { time.value = cursor().toFixed(3); segment[key] = Number(time.value); markDirty(); };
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
      for (const [group, label] of [['coarse', '粗粒 TAG'], ['fine', '细 TAG']]) {
        const section = node('section', 'qc-tag-section'); section.append(node('h4', '', label), node('small', 'qc-hint', group === 'coarse' ? '\u53ef\u89c1 12 \u9879 TAG \u5168\u90e8\u5fc5\u586b\uff1b\u4efb\u52a1\u7c7b\u578b\u7531 PointNav / ObjectNav \u81ea\u52a8\u5e26\u5165' : '\u56f0\u96be\u969c\u788d\u7269\u53ef\u591a\u9009\uff0c\u201c\u65e0\u201d\u4e0e\u5176\u4ed6\u9009\u9879\u4e92\u65a5'));
        const fields = node('div', 'qc-fields qc-tag-fields');
        tagSchema.fields.filter(def => def.group === group && def.key !== 'task_label').forEach(def => {
          fields.append(def.key === 'obstacle_count' ? obstacleCountField(segment) : tagField(def, segment));
        });
        section.append(fields); card.append(section);
      }
      const syncTaskFields = () => {
        const objectNav = card.querySelector('[data-key="task_type"]').value === 'ObjectNav';
        categoryPicker.hidden = !objectNav;
        card.querySelector('[data-key="object_category"]').closest('label').hidden = !objectNav || card.querySelector('[data-key="object_category_choice"]').value !== 'other';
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
        if (key === 'task_type') card.__taskType = segment.task_type;
        if (key === 'task_type' || key === 'object_category_choice') syncTaskFields();
      }; });
      syncTaskFields(); segRoot.append(card);
    }); updateTagProgress();
  }
  document.addEventListener('vln:pixel-pick', event => {
    const detail = event.detail || {};
    if (busy) { status('标注正在保存，请完成后再点选目标像素', 'warning'); return; }
    if (!selectedId || !loaded || !detail.camera || !Number.isFinite(detail.x) || !Number.isFinite(detail.y)) return;
    if (detail.kind === 'depth' || /depth/i.test(String(detail.camera))) { status('\u8bf7\u70b9\u51fb RGB \u56fe\u50cf\u4e2d\u7684\u76ee\u6807\uff1b\u6df1\u5ea6\u56fe\u4ec5\u7528\u4e8e\u8ba1\u7b97\u4e16\u754c\u5750\u6807', 'warning'); return; }
    const t = Number(detail.t);
    const index = (documentData.segments || []).findIndex(segment => segment.task_type === 'ObjectNav' &&
      Number.isFinite(segment.nav_start) && Number.isFinite(segment.nav_stop) &&
      Number.isFinite(t) && t >= segment.nav_start && t <= segment.nav_stop) >= 0
      ? (documentData.segments || []).findIndex(segment => segment.task_type === 'ObjectNav' &&
        Number.isFinite(segment.nav_start) && Number.isFinite(segment.nav_stop) && t >= segment.nav_start && t <= segment.nav_stop)
      : (documentData.segments || []).findIndex(segment => segment.task_type === 'ObjectNav');
    if (index < 0) { status('请先添加 ObjectNav 任务段，再点选目标像素', 'warning'); return; }
    const segment = documentData.segments[index];
    const world = detail.world || detail.world_point;
    const position = world?.position || world?.coordinates || world?.point || world || {};
    const wx = Number(position.x), wy = Number(position.y), wz = Number(position.z);
    const worldFrame = String(world?.world_frame || world?.frame_id || world?.frame || world?.coordinate_frame || '').trim();
    const worldXYZ = Array.isArray(world?.world_xyz_m) ? world.world_xyz_m.map(Number) : [wx, wy, wz];
    const hasWorld = Boolean(worldFrame) && worldXYZ.length === 3 && worldXYZ.every(Number.isFinite);
    const worldCoordinate = hasWorld ? {world_frame: worldFrame, coordinate_unit: 'meters', world_xyz_m: worldXYZ,
      source: 'human_rgb_click', timestamp_s: Number.isFinite(t) ? t : null, camera: String(detail.camera)} : null;
    segment.pixel_goal = {camera: String(detail.camera), x: Math.round(detail.x), y: Math.round(detail.y),
      source: 'human', confidence: null, timestamp_s: Number.isFinite(t) ? t : null,
      image_width: Number.isFinite(detail.width) ? Math.round(detail.width) : null,
      image_height: Number.isFinite(detail.height) ? Math.round(detail.height) : null,
      sample_id: detail.sample_id ?? null, bag_timestamp_ns: detail.bag_timestamp_ns ?? null,
      header_timestamp_ns: detail.header_timestamp_ns ?? null, frame_id: detail.frame_id || '',
      coordinate_space: detail.coordinate_space || 'native_image_pixels',
      ...(worldCoordinate ? {world_coordinate: worldCoordinate} : {})};
    renderSegments(); markDirty();
    status(hasWorld
      ? `\u5df2\u8bb0\u5f55\u4efb\u52a1\u6bb5 ${index + 1} \u7684\u50cf\u7d20\u53ca\u4e16\u754c\u5750\u6807\uff1a(${worldXYZ.map(value => value.toFixed(3)).join(', ')}) ${worldFrame}`
      : `\u5df2\u8bb0\u5f55\u4efb\u52a1\u6bb5 ${index + 1} \u7684\u76ee\u6807\u50cf\u7d20\uff1b\u8f6c\u6362\u65f6\u5c06\u7528\u540c\u5e27\u6df1\u5ea6\u3001\u6807\u5b9a\u548c odom \u751f\u6210\u4e16\u754c\u5750\u6807`, 'ready');
  });
  function renderReport(report) {
    currentReport = report; reportRevision = report?.report_revision || null;
    const state = report?.overall_status || report?.status;
    $('qc-auto-scan-state').textContent = report?.mode === 'full' ? '全量检查已完成' : '等待后台全量检查';
    if (!report) { status('等待后台检查，可先标注', 'warning'); return; }
    if (state === 'error' || report.scan_error) { status('后台检查异常，请刷新或联系管理员', 'error'); return; }
    if (state === 'running') { status('后台检查中，可先标注', 'warning'); return; }
    status(documentData.status === 'approved' ? '已确认 · 转换进度见任务列表' : '待标注');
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
    selectedId = nextId; const generation = ++loadGeneration; dirty = false; loaded = false; scanRunning = false; scanStamp = '';
    activeDraft = null; durableDraft = false; draftReportRevision = null; draftWriteKey = null; initiatedScan = null; draftConflict = false;
    sharedNotice.hidden = true; renderReviewNotes(null); setBusy(true);
    if (!selectedId) { status('等待选择录制'); setBusy(false); return; }
    status('正在加载', 'warning');
    try {
      const [doc, report, versions, auth] = await Promise.all([request(api('/qc/document')), request(api('/qc/report')).catch(() => null), Promise.resolve({versions: []}), request(api('/annotation')).catch(() => ({})), loadObjectCategories(), loadTagSchema()]);
      if (generation !== loadGeneration) return;
      csrfToken = doc.csrf_token || auth.csrf_token || '';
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
    finally { if (generation === loadGeneration) { setBusy(false); pollScan(); } }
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
    if (!selectedId || busy || !loaded) return;
    markDirty();
    const data = structuredClone(collect()); data.status = 'draft'; data.segments.forEach(segment => { segment.status = 'draft'; });
    try {
      setBusy(true);
      const result = await request(api('/qc/document'), {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Annotation-Token': csrfToken}, body: JSON.stringify({expected_version: docVersion, document: data})});
      acceptSaved(result, data); status('草稿已同步'); sharedChanged();
    } catch (error) { persistDraft(); status(`保存失败（本地修改保留）：${error.message}`, 'error'); }
    finally { setBusy(false); }
  }
  function completionIssue(data, reviewer) {
    if (!data.segments.length) return '请先添加至少一个实际导航任务段，填写 Nav_Start / Nav_Stop；空标注不能完成质检';
    if (data.segments.some(segment => !supportedTask(segment.task_type))) return '当前仅支持 PointNav 点导航和 ObjectNav 物体导航；历史类型请保留草稿，核实任务后再选择受支持类型';
    if (data.segments.some(segment => segment.task_type === 'ObjectNav' && !segment.category)) return 'ObjectNav 需要一个目标类别以生成训练标签；请选择类别或在“其他”填写名称';
    if (!data.operator || !reviewer) return '请在左侧“我是”选择本人姓名，或填写标注员姓名';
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
      if (!segment.instruction?.trim()) return prefix + '请填写任务指令';
      const missing = tagSchema.fields.find(def => !tagFilled(def, segment.tags?.[def.key], segment.tags));
      if (missing) return prefix + '请完成必填 TAG：' + missing.label;
      const start = segment.nav_start, stop = segment.nav_stop;
      if (!Number.isFinite(start) || !Number.isFinite(stop) || start < 0 || stop <= start || stop > duration + 0.001) return prefix + '请填写录制时长内有效的 Nav_Start / Nav_Stop，导航结束须晚于开始';
    }
    return '';
  }
  async function complete() {
    if (!selectedId || busy || !loaded) return;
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
      status(['failed', 'blocked', 'error'].includes(conversionState) ? '质检完成；转换尚未成功，请查看转换详情' : '质检完成；Episode 转换由后台自动处理', 'ready');
      sharedChanged();
    } catch (error) { draftConflict = true; persistDraft(); status(`提交未完成（本地修改保留）：${error.message}；若提示版本冲突，请核对最新报告和标注后重试`, 'error'); }
    finally { setBusy(false); }
  }
  async function publish() { const label = $('qc-version-label').value.trim(); if (!label) { status('请填写版本标签', 'warning'); return; } try { setBusy(true); const result = await request(api('/qc/versions'), {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Annotation-Token': csrfToken}, body: JSON.stringify({label})}); renderVersions(result); status('数据集版本已生成', 'ready'); } catch (error) { status(`归档未生成：${error.message}`, 'error'); } finally { setBusy(false); } }
  $('qc-add-segment').onclick = () => {
    collect(); documentData.segments ||= [];
    const segment = {id: `segment-${newDraftId()}`, task_type: '', quality: 'pending', nav_start: cursor(), tags: {}};
    documentData.segments.push(segment); renderSegments(segment.id); markDirty();
    const card = segRoot.querySelector('.qc-segment');
    card?.scrollIntoView({block: 'start', behavior: 'smooth'});
    card?.querySelector('[data-key="task_type"]')?.focus({preventScroll: true});
  };
  $('qc-scan-sample').onclick = () => scan('sampled'); $('qc-scan-full').onclick = () => scan('full'); $('qc-reload').onclick = () => loadAll(true); $('qc-save').onclick = save; $('qc-approve').onclick = complete; $('qc-publish').onclick = publish;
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
    canSwitch(id) { if (id === selectedId) return true; if (busy) { status('请等待当前检查或保存完成后再切换录制', 'warning'); return false; } return !dirty || persistDraft() || confirm('浏览器无法保存草稿，切换后仅本页保留，关闭页面可能丢失。建议先保存到服务器，仍要切换？'); },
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
