'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const state = {id:null, version:0, enabled:false, token:'', dirty:false, busy:false, loading:false, conflict:false, generation:0, controller:null};
  const endpoint = (id, action='annotation') => `/api/timeline/${encodeURIComponent(id)}/${action}`;
  const message = (text, error=false) => { $('annotation-message').textContent=text; $('annotation-message').classList.toggle('error',error); };
  function controls() {
    $('annotation-fields').disabled=!state.enabled||state.busy;
    $('annotation-save').disabled=!state.enabled||state.busy||state.conflict||!state.dirty;
    $('annotation-reload').disabled=!state.id||state.busy;
    $('annotation-history-button').disabled=!state.enabled||state.busy;
  }
  function setDirty() { state.dirty=true; $('annotation-badge').textContent='未保存'; if(!state.conflict)message('有未保存的修改；切换录制或关闭页面前请保存。'); controls(); }
  function renderAnnotation(record) {
    $('annotation-instruction').value=record?.instruction_text||'';
    $('annotation-task').value=record?.task_type||'VLN';
    const language=record?.language||'zh-CN', languageSelect=$('annotation-language');
    if(![...languageSelect.options].some(o=>o.value===language)){const option=document.createElement('option');option.value=language;option.textContent=language;languageSelect.append(option);}
    languageSelect.value=language;
    $('annotation-author').value=record?.author||'';
    $('annotation-status').value=record?.status||'draft';
    state.version=record?.version||0;state.dirty=false;state.conflict=false;
    $('annotation-conflict').hidden=true;
    $('annotation-badge').textContent=record ? `v${record.version} · ${record.status==='approved'?'已确认':'草稿'}` : '未标注';
    $('annotation-meta').textContent=record ? `v${record.version} · ${record.author||'未署名'} · ${new Date(record.updated_at).toLocaleString('zh-CN',{hour12:false})}` : '尚未保存';
  }
  async function load(id) {
    state.controller?.abort();state.controller=new AbortController();const generation=++state.generation;
    state.id=id;state.enabled=false;state.token='';state.busy=true;state.loading=true;state.conflict=false;state.dirty=false;
    renderAnnotation(null);$('annotation-original').textContent='—';$('annotation-history').hidden=true;$('annotation-history').replaceChildren();message('正在读取人工标注…');controls();
    try {
      const response=await fetch(endpoint(id),{cache:'no-store',signal:state.controller.signal});
      const data=await response.json();if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);
      if(generation!==state.generation)return;
      state.enabled=data.enabled===true;state.token=data.csrf_token||'';renderAnnotation(data.annotation);
      $('annotation-original').textContent=String(data.reference?.original_instruction||'采集时未提供指令');
      $('annotation-export').hidden=!state.enabled;$('annotation-export-all').hidden=!state.enabled;
      message(state.enabled ? '填写与实际录制一致的指令。保存为草稿，或复核后选择“已确认”。' : '当前服务未开启标注存储，请用独立 --annotations-root 启动回放服务；原始数据仍可只读回放。');
    } catch(error) { if(error.name!=='AbortError'&&generation===state.generation)message(`标注读取失败：${error.message}`,true); }
    finally { if(generation===state.generation){state.loading=false;state.busy=false;controls();} }
  }
  async function save() {
    if(!state.id||!state.enabled||state.busy||state.conflict)return;
    const instruction=$('annotation-instruction').value.trim();
    if(!instruction||/^[?\uFFFD\s]+$/.test(instruction)){message('请填写有效指令，不能留空或只有问号。',true);return;}
    const id=state.id,generation=state.generation;
    const body={expected_version:state.version,instruction_text:instruction,author:$('annotation-author').value,
      task_type:$('annotation-task').value,language:$('annotation-language').value,status:$('annotation-status').value};
    state.busy=true;message('正在保存标注…');controls();
    try {
      const response=await fetch(endpoint(id),{method:'POST',headers:{'Content-Type':'application/json','X-Annotation-Token':state.token},body:JSON.stringify(body)});
      const data=await response.json();if(generation!==state.generation)return;
      if(response.status===409){state.conflict=true;$('annotation-conflict').hidden=false;$('annotation-conflict').textContent=`服务器已有更新的 v${data.current?.version||0}：\n${data.current?.instruction_text||''}\n你的输入已保留。请先复制需要保留的内容，再点“重新加载”合并后保存。`;message('版本冲突：未覆盖他人的标注，也未丢弃你的输入。',true);return;}
      if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);
      renderAnnotation(data.annotation);message(`已保存 v${data.version}；原始录包和原指令均未修改。`);
      document.dispatchEvent(new CustomEvent('timeline-annotation-saved',{detail:{id,annotation:data.annotation}}));
    } catch(error){if(generation===state.generation)message(`保存未确认：${error.message}。你的输入已保留；重新加载可核对服务器版本。`,true);}
    finally{if(generation===state.generation){state.busy=false;controls();}}
  }
  async function history() {
    if(!state.id||!state.enabled)return;const id=state.id,generation=state.generation;
    $('annotation-history').hidden=false;$('annotation-history').textContent='读取历史版本…';
    try {
      const response=await fetch(endpoint(id,'annotation-history'),{cache:'no-store'});const data=await response.json();
      if(generation!==state.generation)return;if(!response.ok)throw new Error(data.error||`HTTP ${response.status}`);
      $('annotation-history').replaceChildren();
      for(const revision of data.revisions||[]){const details=document.createElement('details'),summary=document.createElement('summary'),text=document.createElement('pre');
        summary.textContent=`v${revision.version} · ${revision.status==='approved'?'已确认':'草稿'} · ${revision.author||'未署名'} · ${revision.updated_at}`;text.textContent=revision.instruction_text;details.append(summary,text);$('annotation-history').append(details);}
      if(!data.revisions?.length)$('annotation-history').textContent='尚无保存版本。';
    }catch(error){if(generation===state.generation)$('annotation-history').textContent=`读取历史失败：${error.message}`;}
  }
  $('annotation-fields').addEventListener('input',setDirty);$('annotation-fields').addEventListener('change',setDirty);
  $('annotation-save').addEventListener('click',save);$('annotation-history-button').addEventListener('click',history);
  $('annotation-reload').addEventListener('click',()=>{if(!state.dirty||confirm('重新加载会放弃尚未保存的输入。是否继续？'))load(state.id);});
  window.addEventListener('beforeunload',event=>{if(state.dirty||state.busy){event.preventDefault();event.returnValue='';}});
  window.VLNAnnotations={canSwitch(id){if(id===state.id)return !state.dirty&&!state.busy;if(state.busy&&!state.loading){message('标注正在读取或保存，请稍后切换录制。');return false;}return !state.dirty||confirm('当前录制有未保存的标注，切换会丢弃这些修改。是否继续？');},selectSession:load};
})();
