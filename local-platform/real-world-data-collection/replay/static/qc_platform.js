'use strict';
/* Build the QC entry from the shared timeline viewer without mixing QC into
 * the data-replay entry.  This file is external so the timeline server's
 * strict Content-Security-Policy can remain free of unsafe-inline scripts. */
(() => {
  const analyticsUrl = ['localhost', '127.0.0.1', '::1'].includes(location.hostname)
    ? '/qc_analytics.html' : 'http://qc.example.invalid:43195/';
  const loading = document.getElementById('qc-loading');
  const fail = error => {
    if (!loading) return;
    loading.dataset.error = '1';
    loading.textContent = `质检工作台加载失败：${error?.message || error}`;
  };
  const loadScript = src => new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = src;
    script.onload = resolve;
    script.onerror = () => reject(new Error(src));
    document.body.append(script);
  });
  fetch('/timeline.html', {cache: 'no-store'})
    .then(response => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.text();
    })
    .then(source => {
      const parsed = new DOMParser().parseFromString(source, 'text/html');
      parsed.title = '真机数据质检 · QC Workbench';
      parsed.body.classList.add('qc-only-platform', 'qc-label-platform');
      const title = parsed.querySelector('.app-header h1');
      if (title) title.textContent = '真机数据质检';
      const subtitle = parsed.querySelector('.app-header .brand p');
      if (subtitle) subtitle.textContent = '看回放 · 填 TAG · 确认转换';
      parsed.querySelector('.platform-banner')?.remove();
      const nav = parsed.querySelector('.header-tools');
      const replayUrl = ['localhost', '127.0.0.1', '::1'].includes(location.hostname)
        ? 'http://127.0.0.1:8093/' : 'http://replay.example.invalid:43193/';
      parsed.querySelectorAll('a[href^="http://127.0.0.1:"]').forEach(link => {
        if (link.id !== 'storage-switch') { link.href = replayUrl; link.dataset.replayLink = '1'; }
      });
      if (nav) {
        nav.querySelectorAll('a:not(#storage-switch)').forEach(link => link.remove());
        const link = parsed.createElement('a');
        link.href = replayUrl;
        link.dataset.replayLink = '1';
        link.textContent = '真机回放';
        nav.insertBefore(link, nav.firstChild);
        const analytics = parsed.createElement('a');
        analytics.href = analyticsUrl;
        analytics.target = '_blank'; analytics.rel = 'noopener';
        analytics.textContent = '\u6570\u636e\u5206\u6790';
        analytics.dataset.analyticsLink = '1';
        nav.append(analytics);
      }
      const access = parsed.querySelector('.readonly');
      if (access) access.textContent = '原始数据只读';
      const collaborationStyle = parsed.createElement('link');
      collaborationStyle.rel = 'stylesheet'; collaborationStyle.href = '/qc_collaboration.css';
      parsed.head.append(collaborationStyle);
      // Keep all existing controls and IDs. Progressive disclosure changes
      // presentation only; hidden fields still retain their data and handlers.
      const style = parsed.createElement('style');
      style.textContent = `
        .qc-only-platform .app-header { height:64px; background:#fff; box-shadow:none; }
        .qc-only-platform .app-header h1 { letter-spacing:-.3px; font-size:19px; }
        .qc-only-platform .brand p { letter-spacing:.3px; }
        .qc-only-platform .header-tools a:first-child { color:#087f78; font-weight:650; }
        .qc-only-platform #storage-switch { display:none !important; }
        .qc-only-platform .shell { grid-template-columns:320px minmax(0,1fr); gap:18px; padding-top:14px; }
        .qc-only-platform .sidebar { grid-template-rows:none; position:sticky; top:12px; max-height:calc(100vh - 132px); overflow:auto; align-content:start; gap:10px; }
        .qc-only-platform .workspace { gap:12px; }
        .qc-only-platform .content-grid { grid-template-columns:1fr; }
        .qc-only-platform .session-title { padding:11px 15px; }
        .qc-only-platform .session-title .eyebrow { display:none; }
        .qc-only-platform .session-title h2 { font-size:15px; margin-top:0; }
        .qc-only-platform .metrics>div { padding:8px 15px; }
        .qc-only-platform .metrics strong { font-size:15px; margin-top:2px; }
        .qc-only-platform .camera-grid { grid-template-columns:repeat(4,minmax(0,1fr)); padding:8px; gap:6px; }
        .qc-only-platform .camera-grid.single { grid-template-columns:1fr; }
        .qc-only-platform .camera-visual { aspect-ratio:16/9; max-height:290px; }
        .qc-only-platform .qc-disclosure { background:#fff; border:1px solid var(--line); border-radius:7px; min-width:0; }
        .qc-only-platform .qc-disclosure>summary { padding:11px 13px; cursor:pointer; color:#46616f; font-size:12px; font-weight:600; }
        .qc-only-platform .qc-disclosure>summary:hover { background:#f5f9fa; }
        .qc-only-platform .qc-disclosure>.panel { border:0; box-shadow:none; border-radius:0 0 7px 7px; }
        .qc-only-platform .qc-technical-body { display:grid; gap:10px; padding:0 10px 10px; }
        .qc-only-platform .qc-technical-body .inspector-column { position:static; min-height:0; }
        .qc-only-platform .qc-optional-instruction .annotation-footnote { display:none; }
        .qc-only-platform .qc-section-nav { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
        .qc-only-platform .qc-section-nav a { color:#416576; text-decoration:none; padding:7px 12px; background:white; border:1px solid var(--line); border-radius:20px; font-size:11px; }
        .qc-only-platform .qc-section-nav a:hover { color:#087f78; border-color:#74b8ae; }
        .qc-only-platform #qc-preview,.qc-only-platform #qc-workbench,.qc-only-platform #qc-team-board { scroll-margin-top:12px; }
        .qc-only-platform .qc-topics-disclosure .topic-panel { max-height:none; }
        .qc-only-platform .qc-topics-disclosure .topic-list { max-height:300px; }
        .qc-only-platform .qc-topics-disclosure .sidebar-note { display:none; }
        @media(min-width:1600px) {
          .qc-only-platform .camera-grid { grid-template-columns:repeat(4,minmax(0,1fr)); }
          .qc-only-platform .camera-grid[data-count="4"] { grid-template-columns:repeat(4,minmax(0,1fr)); }
        }
        @media(max-width:1050px) {
          .qc-only-platform .shell { grid-template-columns:280px minmax(0,1fr); gap:12px; }
          .qc-only-platform .camera-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
        }
        @media(max-width:760px) {
          .qc-only-platform .app-header { height:auto; min-height:62px; }
          .qc-only-platform .header-tools>a { display:flex; }
          .qc-only-platform .shell { display:block; padding:10px 10px 24px; }
          .qc-only-platform .sidebar { position:static; max-height:none; display:grid; grid-template-columns:1fr; }
          .qc-only-platform .camera-grid { grid-template-columns:1fr; }
          .qc-only-platform .qc-section-nav { margin-top:10px; }
        }
      `;
      parsed.head.append(style);
      // Do not execute scripts against the parser DOM. They are loaded after
      // replacing the document, in the same order as timeline.html.
      parsed.querySelectorAll('script').forEach(script => script.remove());
      document.documentElement.replaceWith(parsed.documentElement);
      return loadScript('/timeline.js')
        .then(() => loadScript('/timeline_annotations.js'))
        .then(() => loadScript('/qc_workbench.js'))
        .then(() => loadScript('/qc_collaboration.js'))
        .then(simplifyLayout);
    })
    .catch(fail);

  function simplifyLayout() {
    const workspace = document.querySelector('.workspace');
    if (!workspace) return;
    const disclosure = (element, label, className = '') => {
      if (!element) return null;
      const details = document.createElement('details');
      details.className = `qc-disclosure ${className}`;
      const summary = document.createElement('summary'); summary.textContent = label;
      element.before(details); details.append(summary, element); return details;
    };
    // One primary task list; original catalog remains available as a fallback
    // and as the timeline selection bridge used by the shared task board.
    disclosure(document.querySelector('.library'), '全部录制（备用列表）', 'qc-library-disclosure');
    const topicPicker = disclosure(document.querySelector('.topic-panel'), '相机与话题选择（其他画面可选）', 'qc-topics-disclosure');
    const cameraHeading = document.querySelector('.cameras-panel > .panel-head');
    if (cameraHeading) {
      const hint = cameraHeading.querySelector('p');
      if (hint) hint.textContent = '默认头部、左右手、底盘 RGB；深度及其他画面按需勾选，不影响原始数据。';
      const selectCameras = document.createElement('button');
      selectCameras.className = 'quiet'; selectCameras.type = 'button';
      selectCameras.id = 'qc-select-cameras'; selectCameras.textContent = '可选画面';
      selectCameras.onclick = () => {
        if (!topicPicker) return;
        topicPicker.open = true;
        const kind = document.getElementById('topic-kind');
        if (kind) { kind.value = 'image'; kind.dispatchEvent(new Event('change', {bubbles:true})); }
        topicPicker.scrollIntoView({behavior:'smooth', block:'nearest'});
        document.getElementById('topic-search')?.focus({preventScroll:true});
      };
      cameraHeading.append(selectCameras);
    }
    const content = document.querySelector('.content-grid');
    if (content) content.id = 'qc-preview';
    const bench = document.getElementById('qc-workbench');
    if (content && bench) content.after(bench);
    const annotation = document.getElementById('annotation-panel');
    if (annotation) {
      workspace.append(annotation);
      disclosure(annotation, '整条指令补充（可选，独立于任务分段）', 'qc-optional-instruction');
    }
    // Raw per-message fields are useful for diagnostics, not the default QC flow.
    const diagnostic = document.createElement('div'); diagnostic.className = 'qc-technical-body';
    for (const selector of ['.samples-panel', '.inspector-column']) {
      const element = document.querySelector(selector); if (element) diagnostic.append(element);
    }
    workspace.append(diagnostic);
    disclosure(diagnostic, '技术详情 · 消息、关节与数据下载', 'qc-technical-disclosure');
    const steps = document.createElement('nav'); steps.className = 'qc-section-nav';
    steps.setAttribute('aria-label', '质检步骤');
    for (const [href, label] of [['#qc-team-board', '选择任务'], ['#qc-preview', '回放数据'], ['#qc-workbench', '标注与转换']]) {
      const link = document.createElement('a'); link.href = href; link.textContent = label;
      // Avoid location.hash: task URLs only need their session query parameter.
      link.onclick = event => { event.preventDefault(); document.querySelector(href)?.scrollIntoView({behavior:'smooth', block:'start'}); };
      steps.append(link);
    }
    const analyticsStep = document.createElement('a');
    analyticsStep.href = analyticsUrl;
    analyticsStep.target = '_blank'; analyticsStep.rel = 'noopener';
    analyticsStep.textContent = '\u6570\u636e\u5206\u6790';
    steps.append(analyticsStep);
    workspace.prepend(steps);
    if (content && bench) {
      // Move existing nodes only: preserve form values, handlers, local drafts,
      // camera pixel-picking and the original trajectory canvas identity.
      const review = document.createElement('div'); review.className = 'qc-review-layout';
      const formScroll = document.createElement('div'); formScroll.className = 'qc-review-scroll';
      formScroll.id = 'qc-review-scroll'; formScroll.tabIndex = 0;
      formScroll.setAttribute('role', 'region');
      formScroll.setAttribute('aria-label', '质检填写区，可独立滚动，回放画面保持可见');
      content.before(review); review.append(content, formScroll); formScroll.append(bench);
      for (const selector of ['.qc-optional-instruction', '.qc-technical-disclosure']) {
        const optional = workspace.querySelector(selector); if (optional) formScroll.append(optional);
      }
      const stats = document.getElementById('collection-stats');
      if (stats) { stats.open = false; document.querySelector('.sidebar')?.append(stats); }
      const hint = bench.querySelector('.panel-head p');
      if (hint) hint.textContent = '全部 13 项 TAG 必填；标注完成后直接确认并转换。';
      document.body.classList.add('qc-focused-review');
    }
  }
})();
