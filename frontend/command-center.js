'use strict';
(() => {
  const byId = (id) => document.getElementById(id);
  const node = (tag, cls, text) => { const n=document.createElement(tag); if(cls)n.className=cls; if(text!=null)n.textContent=text; return n; };
  const time = (ts) => Number.isFinite(Number(ts)) ? new Date(Number(ts)*1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}) : '时间未记录';
  const kinds = {leave:'离岗候选',sleep:'睡岗候选'};
  const workflows = {queued:'排队处理中',waiting_review:'待人工复核',review_queued:'复核归档中',reviewed:'已归档',failed:'分析异常'};
  let catalog = [], selected = null, mediaKey = '', cross = null, activity = null;
  let requests = [], requestLoaded = false, requestLoading = false, requestError = false, requestAt = 0;
  let catalogKey = '';
  let backlog={rows:[],total:0,cursors:[null],page:0,next:null,loading:false,loaded:false,error:'',request:0};
  let searchTimer;
  const fullReview=()=>byId('evidenceWorkflow').value==='waiting_review';
  // Evidence only embeds URLs served by this project; no third-party URLs or executable schemes.
  function mediaURL(raw) {
    if (!raw) return null;
    try { const url=new URL(raw,location.href); return ['http:','https:'].includes(url.protocol) && url.origin===location.origin ? url.href : null; } catch (_) {return null;}
  }
  const empty = (title,copy) => { const box=node('div','console-empty');box.append(node('span','empty-symbol','◈'),node('strong','',title),node('p','',copy));return box; };
  function review(id) { if(window.monitorBackendOnline !== false) window.dispatchEvent(new CustomEvent('agent-flow-review',{detail:id})); }
  function mergeEvents() {
    const merged=new Map(catalog.map(e=>[e.id,e]));
    for(const e of window.monitorConsole?.snapshot().alerts || []) { if(!merged.has(e.id) || Number(e.ts)>Number(merged.get(e.id).ts)) merged.set(e.id,e); }
    return [...merged.values()].sort((a,b)=>Number(b.ts)-Number(a.ts));
  }
  function setText(id,text) {const n=byId(id);if(n&&n.textContent!==String(text))n.textContent=text;}
  function renderTelemetry() {
    if(document.hidden)return;
    const snap=window.monitorConsole?.snapshot();if(!snap)return;
    const live=snap.online===true,cameras=snap.cameras,online=cameras.filter(c=>c.online).length,health=snap.agent;
    const events=mergeEvents();
    setText('metricOnline',live?online:0);setText('metricTotal',`/ ${cameras.length} 路`);
    setText('metricCameraNote',!live?'实时连接已断开':online===cameras.length?'所有接入镜头在线':`${cameras.length-online} 路待连接或离线`);
    setText('metricAgent',!live?'已断开':!health?'检查中':!health.enabled?'未启用':health.worker==='running'?'服务在线':'暂不可用');
    setText('metricAgentNote',!health?.enabled?'等待协作服务接入':health.a2a?(health.worker==='running'?'A2A 已连接 · MCP 工作进程在线':'A2A 已连接 · 工作进程不可用'):'A2A 暂不可用');
    const full=window.monitorOperationsSnapshot?.events;
    setText('metricWaiting',full?.waiting_review??events.filter(e=>e.workflow==='waiting_review').length);
    setText('metricWaitingScope',full?(live?'全库统计 · 查看全部待办 ↗':'全库历史统计 · 已断开'):'查看全部待办 ↗');
    setText('metricCross',cross?.cross??'—');setText('metricCrossNote',!live?'历史候选 · 等待恢复连接':cross?`最近加载 ${cross.total} 个匿名目标`:'等待匿名轨迹同步');
    byId('metricOnline').closest('.metric-card').dataset.active=String(live&&online>0);
    byId('metricAgent').closest('.metric-card').dataset.active=String(live&&health?.worker==='running');
    setText('opsLiveStatus',live?'实时状态':'已断开');byId('opsLiveStatus').dataset.online=String(live);
    const detected=cameras.filter(c=>c.online&&c.detect?.enabled!==false&&c.detect).length;
    const stats=[
      ['01','视频感知',!live?'已暂停':`${online} / ${cameras.length} 路在线`,live&&online>0,'实时视频源接入'],
      ['02','目标检测',!live?'已暂停':detected?`${detected} 路结果更新`:'等待检测结果',live&&detected>0,'YOLO 目标与姿态'],
      ['03','事件研判',!live?'已断开':!health?.llm?.configured?'规则模式':health.llm.last_call?.status==='success'?'模型已响应':health.llm.last_call?.status==='unavailable'?'调用失败':'模型待调用',live&&health?.llm?.last_call?.status==='success','本地 LLM · 证据研判'],
      ['04','视觉理解',!live?'已断开':!health?.vision?.configured?'未配置':health.vision.last_call?.status==='success'?'画面已解析':health.vision.last_call?.status==='unavailable'?'调用失败':'等待事件',live&&health?.vision?.last_call?.status==='success','VLM · 事件画面抽样'],
      ['05','样本回流',`${events.filter(e=>e.workflow==='reviewed').length} 件已归档`,live&&events.some(e=>e.workflow==='reviewed'),'人工复核 · 证据回流'],
    ];
    const container=byId('opsServices');
    const key=JSON.stringify(stats);
    if(container.dataset.key!==key){container.dataset.key=key;container.replaceChildren(...stats.map(([number,title,state,ready,description])=>{const row=node('div','ops-service');row.dataset.ready=String(ready);const copy=node('div');copy.append(node('strong','',title),node('small','',description));row.append(node('span','ops-service-number',number),copy,node('span','ops-service-state',state));return row;}));}
    const recent=byId('opsRecent'),recentKey=JSON.stringify(events.slice(0,3).map(e=>[e.id,e.workflow,e.ts]));
    if(recent.dataset.key!==recentKey){recent.dataset.key=recentKey;recent.replaceChildren(...events.slice(0,3).map(e=>{const button=node('button','recent-event');button.type='button';const copy=node('span');copy.append(node('strong','',e.camera_name||e.camera_id),node('small','',time(e.ts)));button.append(node('i',e.workflow==='waiting_review'?'attention':''),copy,node('span','recent-kind',kinds[e.kind]||'检测事件'));button.addEventListener('click',()=>{selected=e.id;window.selectMonitorWorkspace('evidence');renderEvidence();});return button;}));if(!events.length)recent.append(node('p','compact-empty','暂无事件 · 等待检测接入'));}
    const next=JSON.stringify(events.map(e=>[e.id,e.workflow,e.ts,e.video,e.snapshot,e.analysis?.summary]));
    if(next!==catalogKey){catalogKey=next;renderEvidence();}
    if(byId('evidenceReview'))byId('evidenceReview').disabled=!live;
  }
  function filteredEvents() {
    if(fullReview())return backlog.rows;
    const search=byId('evidenceSearch').value.trim().toLowerCase();
    return mergeEvents().filter(e=>(!byId('evidenceKind').value||e.kind===byId('evidenceKind').value)&&(!byId('evidenceWorkflow').value||e.workflow===byId('evidenceWorkflow').value)&&(!search||[e.id,e.camera_name,e.camera_id].some(s=>String(s||'').toLowerCase().includes(search))));
  }
  function renderEvidence() {
    const events=filteredEvents();if(!events.some(e=>e.id===selected))selected=events[0]?.id||null;
    const full=fullReview();byId('reviewPagination').hidden=!full;byId('evidenceAvailability').hidden=!full;
    const mediaLabel={available:'有可用影像',missing:'影像缺失',all:'全部待办'}[byId('evidenceAvailability').value];
    setText('evidenceScope',full?`${mediaLabel} · 每页 30 条 · 最早事件在前`:'最近 200 条事件 · 与 Agent 队列同步');
    setText('evidenceCount',full?backlog.loaded?`${mediaLabel} ${backlog.total} 件 · 本页 ${events.length} 件`:'正在读取全库待办…':`${events.length} 件事件`);
    setText('reviewMediaSummary',backlog.counts?`当前筛选：待复核 ${backlog.counts.all} 件 · 有截图 ${backlog.counts.snapshot} 件 · 有录像 ${backlog.counts.video} 件 · 影像缺失 ${backlog.counts.missing} 件`:'按磁盘实际影像检查，不以数据库中的地址作为有图依据');
    setText('reviewPageState',backlog.loading?'正在读取…':backlog.error||`第 ${backlog.page+1} 页 · 全库匹配 ${backlog.total} 件`);
    byId('reviewPrevious').disabled=backlog.loading||backlog.page===0||window.monitorBackendOnline===false;
    byId('reviewNext').disabled=backlog.loading||!backlog.next||window.monitorBackendOnline===false;
    byId('reviewRefresh').disabled=backlog.loading||window.monitorBackendOnline===false;
    const queue=byId('evidenceList'),scroll=queue.scrollTop;
    queue.replaceChildren(...events.map(e=>{const button=node('button','evidence-card');button.type='button';button.classList.toggle('selected',e.id===selected);button.setAttribute('aria-pressed',String(e.id===selected));
      const url=mediaURL(e.snapshot);if(url){const image=node('img','');image.src=url;image.alt='';image.loading='lazy';image.addEventListener('error',()=>image.replaceWith(node('span','evidence-no-thumb','缺图')));button.append(image);}else button.append(node('span','evidence-no-thumb',e.video?'录像':'无影像'));
      const copy=node('span','evidence-card-copy');copy.append(node('strong','',e.camera_name||e.camera_id||'摄像头'),node('span','',kinds[e.kind]||'检测事件'),node('small','',time(e.ts)));button.append(copy);button.append(node('span',`event-state ${e.workflow==='waiting_review'?'attention':''}`,workflows[e.workflow]||'已记录'));button.addEventListener('click',()=>{selected=e.id;renderEvidence();});return button;}));
    queue.scrollTop=scroll;if(!events.length)queue.append(empty(backlog.loading&&full?'正在读取全库待办':full&&backlog.error?'待办读取失败':'暂无匹配事件',full&&backlog.error?backlog.error:'调整筛选条件，或等待检测事件接入。'));
    const e=events.find(e=>e.id===selected),media=byId('evidenceMedia'),details=byId('evidenceDetails');
    setText('evidenceTitle',e?`${e.camera_name||e.camera_id} · ${kinds[e.kind]||'检测事件'}`:'选择事件查看证据');
    setText('evidenceState',e?workflows[e.workflow]||'已记录':'');
    const nextKey=JSON.stringify([e?.id,e?.video,e?.snapshot]);
    if(nextKey!==mediaKey){mediaKey=nextKey;media.querySelector('video')?.pause();media.replaceChildren();
      if(e){const videoURL=mediaURL(e.video),imageURL=mediaURL(e.snapshot);if(videoURL){const video=node('video');video.controls=true;video.preload='none';video.src=videoURL;if(imageURL)video.poster=imageURL;video.setAttribute('aria-label','告警事件录像');media.append(video);video.addEventListener('error',()=>{media.replaceChildren(empty('录像暂不可用','可查看事件截图，或等待证据写入完成。'));if(imageURL){const img=node('img');img.src=imageURL;img.alt='事件截图';media.append(img);}});}else if(imageURL){const image=node('img');image.src=imageURL;image.alt='告警事件截图';image.addEventListener('error',()=>media.replaceChildren(empty('截图暂不可用','证据可能已过期，请结合事件记录核验。')));media.append(image);}else media.append(empty(e.video_status==='expired'?'历史影像已过期':'影像文件缺失',e.video_status==='expired'?'这条旧事件的原始影像已被清理，当前只保留事件信息。请切换到“有可用影像”查看有图待办。':'本事件没有可读取的截图或录像；可切换到“有可用影像”，或按实际证据情况复核。'));}else media.append(empty('证据视窗','从左侧选择事件，查看截图和录像。'));
    }
    details.replaceChildren();if(!e)return;
    const meta=node('div','evidence-meta');for(const [label,value]of[['事件编号',e.id],['发生时间',time(e.ts)],['复核状态',workflows[e.workflow]||'已记录']]){const item=node('div');item.append(node('span','',label),node('strong','',value));meta.append(item);}details.append(meta);
    const conclusion=node('div','evidence-conclusion');conclusion.append(node('span','view-eyebrow','ASSESSMENT'),node('h3','','事件研判'),node('p','',e.analysis?.llm?.status==='success'?e.analysis.llm.summary:e.analysis?.summary||e.message||'等待事件分析。'));if(e.analysis?.advice)conclusion.append(node('small','',e.analysis.advice));details.append(conclusion);
    const actions=node('div','evidence-actions');const button=node('button','console-button primary','查看证据与人工复核 ↗');button.id='evidenceReview';button.type='button';button.disabled=window.monitorBackendOnline===false;button.addEventListener('click',()=>review(e.id));actions.append(button);
    for(const [raw,label]of[[e.snapshot,'打开原始截图 ↗'],[e.video,'打开原始录像 ↗']]){const url=mediaURL(raw);if(url){const link=node('a','console-button',label);link.href=url;link.target='_blank';link.rel='noopener';actions.append(link);}}
    details.append(actions);
  }
  async function loadBacklog(page=0,reset=false){
    if(!fullReview())return;
    if(window.monitorBackendOnline===false){backlog.error='后端离线，请恢复连接后刷新待办。';renderEvidence();return;}
    clearTimeout(searchTimer);
    if(reset){backlog.cursors=[null];page=0;backlog.rows=[];backlog.loaded=false;}
    const request=++backlog.request;
    const cursor=backlog.cursors[page];
    if(page>0&&!cursor)return;
    backlog.loading=true;backlog.error='';renderEvidence();
    const query=new URLSearchParams({limit:'30',search:byId('evidenceSearch').value.trim(),media:byId('evidenceAvailability').value});
    if(cursor)query.set('cursor',cursor);if(byId('evidenceKind').value)query.set('kind',byId('evidenceKind').value);
    try{
      const response=await fetch('/api/agent/review-queue?'+query,{cache:'no-store',signal:AbortSignal.timeout(8000)});
      if(!response.ok)throw Error(response.status===503?'事件库暂不可用，请稍后刷新。':'全库待办读取失败，请刷新重试。');
      const data=await response.json();if(request!==backlog.request||!fullReview())return;
      backlog.rows=data.alerts;backlog.total=data.total;backlog.counts=data.media_counts;backlog.next=data.next_cursor;backlog.page=page;backlog.loaded=true;
      if(backlog.next)backlog.cursors[page+1]=backlog.next;backlog.cursors.length=page+(backlog.next?2:1);
      if(!backlog.rows.some(e=>e.id===selected))selected=backlog.rows[0]?.id||null;
      byId('evidenceList').scrollTop=0;
    }catch(error){if(request===backlog.request)backlog.error=error.message;}
    finally{if(request===backlog.request){backlog.loading=false;renderEvidence();}}
  }
  async function loadRequests() {
    if(requestLoading||window.monitorBackendOnline===false||document.hidden)return;
    requestLoading=true;byId('learningRefresh').disabled=true;
    try{const response=await fetch('/api/agent/retraining-requests?limit=200',{cache:'no-store',signal:AbortSignal.timeout(5000)});if(!response.ok)throw Error('unavailable');const data=await response.json();if(window.monitorBackendOnline===false)return;requests=Array.isArray(data.requests)?data.requests:[];requestLoaded=true;requestError=false;requestAt=Date.now();}
    catch(_){requestError=true;}finally{requestLoading=false;byId('learningRefresh').disabled=false;renderLearning();}
  }
  function renderLearning() {
    setText('learningCount',requestLoaded?requests.length:'—');setText('learningSync',window.monitorBackendOnline===false?'后端离线 · 历史样本':requestError?'同步失败 · 可重试':requestAt?`同步于 ${new Date(requestAt).toLocaleTimeString('zh-CN',{hour12:false})}`:'等待同步');
    const list=byId('learningList');list.replaceChildren();
    if(!requests.length){list.append(empty(requestError?'样本池暂不可用':requestLoaded?'候选样本池为空':'等待连接样本池',requestError?'检查协作服务状态后重试。':'人工复核结果回流后，可用证据会自动进入候选样本池。'));return;}
    const table=node('table','sample-table');const head=node('thead'),tr=node('tr');for(const text of ['来源事件','候选类别','人工结论','样本状态','操作'])tr.append(node('th','',text));head.append(tr);table.append(head);const body=node('tbody');
    for(const r of requests){const row=node('tr'),payload=r.payload||{},event=mergeEvents().find(e=>e.id===r.event_id);const source=node('td');source.append(node('strong','',event?.camera_name||payload.camera_id||'摄像头'),node('small','',r.event_id));row.append(source,node('td','',kinds[payload.candidate_type]||'检测事件'),node('td','',payload.review_decision==='confirmed'?'确认告警':payload.review_decision==='dismissed'?'驳回告警':'待核验'),node('td','',r.media_availability?.available===false?'证据不可用':({draft:'标注草稿',annotated:'已标注',excluded:'已排除',evidence_expired:'证据已过期',pending_annotation:'待标注'}[r.annotation_status||r.status]||r.status||'待核验')));const actions=node('td'),button=node('button','text-action','查看证据 ↗');button.type='button';button.addEventListener('click',()=>review(r.event_id));button.disabled=window.monitorBackendOnline===false;actions.append(button);const annotate=node('button','text-action annotation-open',r.annotation_status==='annotated'?'编辑标注':r.annotation_status==='draft'?'继续标注':'开始标注');annotate.type='button';annotate.disabled=window.monitorBackendOnline===false||r.status==='evidence_expired'||r.media_availability?.available===false;annotate.title=annotate.disabled?'当前证据不可用，无法标注':'';annotate.addEventListener('click',()=>window.dispatchEvent(new CustomEvent('monitor-annotate-sample',{detail:r.id})));actions.append(annotate);row.append(actions);body.append(row);}table.append(body);list.append(table);
  }
  window.addEventListener('monitor-event-catalog',e=>{catalog=e.detail;renderTelemetry();});
  window.addEventListener('monitor-reid-summary',e=>{cross=e.detail;renderTelemetry();});
  window.addEventListener('monitor-agent-activity',e=>{activity=e.detail;byId('opsLiveStatus').title=`最近协作：${time(activity.ts)}`;});
  window.addEventListener('monitor-backend-change',()=>{renderTelemetry();renderLearning();});
  window.addEventListener('monitor-workspace-change',e=>{if(e.detail==='evidence'){renderEvidence();if(fullReview()&&!backlog.loaded&&!backlog.loading)loadBacklog(0,true);}if(e.detail==='learning'){renderLearning();loadRequests();}});
  for(const id of ['evidenceSearch','evidenceKind','evidenceWorkflow','evidenceAvailability'])byId(id).addEventListener(id==='evidenceSearch'?'input':'change',()=>{
    clearTimeout(searchTimer);backlog.request++;backlog.loading=false;
    if(fullReview()){
      if(id==='evidenceSearch'){backlog.loading=true;renderEvidence();searchTimer=setTimeout(()=>loadBacklog(0,true),300);}else loadBacklog(0,true);
    }else renderEvidence();
  });
  byId('metricWaitingScope').addEventListener('click',()=>{clearTimeout(searchTimer);backlog.request++;backlog.loading=false;backlog.loaded=false;byId('evidenceWorkflow').value='waiting_review';byId('evidenceKind').value='';byId('evidenceSearch').value='';byId('evidenceAvailability').value='available';window.selectMonitorWorkspace('evidence');});
  byId('reviewRefresh').addEventListener('click',()=>loadBacklog(backlog.page));
  byId('reviewPrevious').addEventListener('click',()=>loadBacklog(backlog.page-1));
  byId('reviewNext').addEventListener('click',()=>loadBacklog(backlog.page+1));
  window.addEventListener('monitor-review-submitted',()=>{if(fullReview())loadBacklog(backlog.page);});
  byId('learningRefresh').addEventListener('click',loadRequests);
  window.addEventListener('monitor-annotation-saved',loadRequests);
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){renderTelemetry();if(document.body.dataset.workspace==='learning')loadRequests();}});
  setInterval(renderTelemetry,1000);setInterval(()=>{if(document.body.dataset.workspace==='learning')loadRequests();},15000);
  renderTelemetry();renderEvidence();renderLearning();
})();
