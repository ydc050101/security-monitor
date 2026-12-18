'use strict';

(() => {
  const stages = {
    perception: { title: '视频感知', caption: 'YOLO 与画面理解', icon: ['M2 6h12v12H2z', 'm14 10 6-3v10l-6-3'] },
    analysis: { title: '事件研判', caption: '模型决策与工具', icon: ['M9 3 2 7v9l7 4 7-4V7z', 'M9 8v5', 'M9 16h.01', 'm17 3 3 3', 'm17 20 3-3'] },
    alarm: { title: '告警处置', caption: '核对与人工复核', icon: ['M5 9a6 6 0 0 1 12 0c0 7 3 7 3 9H2c0-2 3-2 3-9', 'M8 21h6'] },
    communication: { title: '任务协作', caption: 'Agent 任务交接', icon: ['M2 5h7v6H2z', 'M13 13h7v6h-7z', 'M9 8h7v5', 'M13 16H6v-5'] },
    feedback: { title: '证据回流', caption: '保存证据与结论', icon: ['M4 3h11l4 4v14H4z', 'M14 3v5h5', 'm7 14 3 3 5-6'] },
    retraining: { title: '训练准备', caption: '筛选重训候选', icon: ['M11 2v4', 'M11 18v4', 'M2 11h4', 'M18 11h4', 'M6 6h10v10H6z', 'M9 9h4v4H9z'] },
  };
  const statusLabels = { running: '处理中', completed: '已完成', waiting: '待复核', unavailable: '暂不可用', pending: '待标注', skipped: '已跳过' };
  const workflowLabels = { queued: '处理中', waiting_review: '待人工复核', review_queued: '复核归档中', reviewed: '已归档', failed: '分析异常' };
  const byId = (id) => document.getElementById(id);
  const records = new Map();
  const events = new Map();
  const detailRequests = new Set();
  const camera = byId('agentFlowCamera');
  const connection = byId('agentFlowConnection');
  const list = byId('agentFlowList');
  const stageNav = byId('agentFlowStages');
  let selectedEvent = null;
  let stageFilter = '';
  let followLatest = true;
  let paused = false;
  let disabled = false;
  let liveConnected = false;
  let renderPending = false;
  let metadataLoading = false;
  let requestLoading = false;
  let source;
  let lastSync = null;
  let renderedEvent = null;

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }
  const timeText = (ts) => new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false });
  function openReview(eventId) {
    window.dispatchEvent(new CustomEvent('agent-flow-review', { detail: eventId }));
  }
  function labelForEvent(event, latest) {
    if (!liveConnected) return '历史记录';
    if (event?.workflow && workflowLabels[event.workflow]) return workflowLabels[event.workflow];
    if (latest?.status === 'waiting') return '待人工复核';
    if (latest?.status === 'unavailable') return '协作暂不可用';
    return '处理中';
  }
  function cameraLabel(event, fallback) {
    const name = event?.camera_name || fallback;
    return /^\d+$/.test(name) ? `摄像头 ${name}` : name;
  }
  function stageState(rows, stage) {
    const last = rows.filter((row) => row.stage === stage).at(-1);
    if (!last) return 'idle';
    if (stage === 'communication' && last.status === 'running') {
      const outcome = rows.find((row) => row.seq > last.seq && row.stage !== 'communication'
        && ['completed', 'waiting', 'pending', 'skipped', 'unavailable'].includes(row.status));
      if (outcome) return outcome.status === 'unavailable' ? 'unavailable' : 'completed';
    }
    return last.status;
  }
  function icon(paths) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    for (const data of paths) {
      const path = document.createElementNS(svg.namespaceURI, 'path');
      path.setAttribute('d', data);
      svg.append(path);
    }
    return svg;
  }
  for (const [key, stage] of Object.entries(stages)) {
    const button = el('button', 'agent-stage');
    button.type = 'button';
    button.dataset.stage = key;
    button.setAttribute('aria-pressed', 'false');
    button.append(icon(stage.icon), el('span', 'agent-stage-title', stage.title), el('span', 'agent-stage-caption', stage.caption), el('span', 'agent-stage-state', '未记录'));
    button.addEventListener('click', () => {
      followLatest = false;
      stageFilter = stageFilter === key ? '' : key;
      render();
    });
    stageNav.append(button);
  }

  function groupedEvents() {
    const groups = new Map();
    for (const row of records.values()) {
      if (camera.value && row.camera_id !== camera.value) continue;
      if (!groups.has(row.event_id)) groups.set(row.event_id, []);
      groups.get(row.event_id).push(row);
    }
    return [...groups.entries()].sort((a, b) => b[1].at(-1).seq - a[1].at(-1).seq);
  }
  function render() {
    const groups = groupedEvents();
    if (followLatest || !groups.some(([id]) => id === selectedEvent)) selectedEvent = groups[0]?.[0] || null;
    const rows = groups.find(([id]) => id === selectedEvent)?.[1] || [];
    const event = events.get(selectedEvent);
    const visualState = event?.analysis?.vision;
    const visualMissing = !visualState?.successful_samples && (
      ['evidence_expired','event_media_missing','no_event_frames'].includes(visualState?.reason)
      || rows.some(row => row.dedupe_key?.endsWith(':vision:done') && row.status === 'unavailable'
        && row.message.includes('历史事件影像已过期或缺失')));
    const latest = rows.at(-1);
    const stats = byId('agentFlowStats');
    stats.replaceChildren();
    const waiting = groups.filter(([id]) => events.get(id)?.workflow === 'waiting_review').length;
    const navCount = byId('agentNavCount');
    if (navCount) { navCount.textContent = String(waiting); navCount.hidden = waiting === 0; navCount.title = '当前列表中待复核的事件'; }
    const feedback = groups.filter(([, entries]) => entries.some((row) => row.stage === 'feedback' && row.status === 'completed')).length;
    for (const [label, value] of [['当前列表', groups.length], ['待复核', waiting], ['已回流', feedback]]) {
      const item = el('span', 'agent-stat');
      item.append(el('b', '', String(value)), document.createTextNode(label));
      stats.append(item);
    }
    stats.title = '统计范围：已加载的最近执行记录及事件状态';
    byId('agentEventCount').textContent = String(groups.length);
    const queue = byId('agentEventList');
    const queueScroll = queue.scrollTop;
    queue.replaceChildren();
    for (const [id, entries] of groups.slice(0, 30)) {
      const metadata = events.get(id);
      const last = entries.at(-1);
      const button = el('button', 'agent-event-card');
      button.type = 'button';
      button.dataset.eventId = id;
      button.classList.toggle('selected', id === selectedEvent);
      button.setAttribute('aria-pressed', String(id === selectedEvent));
      const top = el('span', 'agent-event-card-top');
      const occurred = metadata?.ts;
      const stamp = el('time', '', occurred ? '发生 ' + new Date(occurred*1000).toLocaleString('zh-CN', {month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}) : '处理 ' + timeText(last.ts));
      stamp.title = occurred ? `事件发生：${new Date(occurred*1000).toLocaleString('zh-CN',{hour12:false})}；最近处理：${new Date(last.ts*1000).toLocaleString('zh-CN',{hour12:false})}` : '事件详情加载中，当前显示处理时间';
      top.append(el('strong', '', cameraLabel(metadata, last.camera_id)), stamp);
      const kind = metadata?.kind === 'sleep' ? '睡岗候选' : metadata?.kind === 'leave' ? '离岗候选' : '检测事件';
      const seat = metadata?.workstation_id != null ? ` · 岗位 ${metadata.workstation_id}` : '';
      const state = el('span', 'agent-event-card-bottom');
      state.append(el('span', '', kind + seat), el('span', 'agent-event-status', labelForEvent(metadata, last)));
      const copy = el('span', 'agent-event-card-copy'); copy.append(top, state);
      if (metadata?.snapshot) {
        const image = el('img', 'agent-event-thumb'); image.src = metadata.snapshot; image.alt = ''; image.loading = 'lazy'; image.addEventListener('error', () => image.hidden = true); button.append(image);
      }
      button.append(copy);
      button.addEventListener('click', () => {
        selectedEvent = id;
        followLatest = false;
        stageFilter = '';
        render();
        loadSelectedEvent(id);
      });
      queue.append(button);
    }
    queue.scrollTop = queueScroll;
    if (!groups.length) queue.append(el('p', 'agent-queue-empty', disabled ? 'Agent 尚未启用' : '暂无事件'));
    byId('agentFollowLatest').setAttribute('aria-pressed', String(followLatest));
    for (const button of stageNav.querySelectorAll('button')) {
      const key = button.dataset.stage;
      const state = key === 'analysis' && event?.workflow === 'reviewed' ? 'completed' : stageState(rows, key);
      button.classList.toggle('active', key === stageFilter);
      button.dataset.status = state;
      button.setAttribute('aria-pressed', String(key === stageFilter));
      button.querySelector('.agent-stage-state').textContent = liveConnected
        ? key === 'analysis' && event?.workflow === 'reviewed' ? '已复核' : key === 'perception' && visualState?.successful_samples > 0 ? '已读取' : key === 'perception' && visualMissing ? '证据缺失' : statusLabels[state] || '未记录' : '历史记录';
    }
    byId('agentStageReset').hidden = !stageFilter;
    byId('agentOpenReview').hidden = !selectedEvent;
    byId('agentOpenReview').disabled = window.monitorBackendOnline === false;
    byId('agentDetailTitle').textContent = selectedEvent ? `${cameraLabel(event, latest.camera_id)} · 执行轨迹` : '执行轨迹';
    const summary = byId('agentEventSummary');
    summary.replaceChildren();
    summary.hidden = !selectedEvent;
    if (selectedEvent) {
      const state = el('span', 'agent-summary-state', labelForEvent(event, latest));
      state.dataset.workflow = event?.workflow || '';
      const llm = event?.analysis?.llm;
      const copy = el('div', 'agent-summary-copy');
      copy.append(el('p', '', llm?.status === 'success' ? llm.summary : event?.analysis?.summary || latest.message));
      if (event?.analysis?.advice) copy.append(el('p', 'agent-advice', event.analysis.advice));
      const meta = el('span', 'agent-summary-meta', llm?.status === 'success' ? '模型辅助研判 · 以证据与人工复核为准' : '规则研判 · 等待补充证据');
      meta.title = selectedEvent;
      if (event?.ts) copy.append(el('small', 'agent-visual-hint', `事件发生：${new Date(event.ts*1000).toLocaleString('zh-CN',{hour12:false})} · 最近处理：${new Date(latest.ts*1000).toLocaleString('zh-CN',{hour12:false})}`));

      copy.append(meta);
      summary.append(state, copy);
    }
    const perception = byId('agentPerception');
    const opened = new Set(perception.dataset.eventId === selectedEvent
      ? [...perception.querySelectorAll('details[open]')].map((node) => node.dataset.key) : []);
    perception.dataset.eventId = selectedEvent || '';
    const media = event ? window.EvidenceMedia.create(event, perception.querySelector('.review-media')) : null;
    perception.replaceChildren();
    if (media) perception.append(media);
    if (visualMissing) perception.append(el('p', 'agent-visual-hint', '这条事件的原始影像已缺失，无法复核当时画面；这是本事件的证据状态，不代表实时视频或视觉模型离线。'));
    const visual = event?.analysis?.vision;
    const tools = event?.analysis?.tool_results || [];
    perception.hidden = !selectedEvent || !event;
    if (visual) {
      const head = el('div', 'agent-perception-head');
      const count = visual.successful_samples || 0;
      head.append(el('strong', '', '画面理解与行动'), el('span', '', count ? `已读取 ${count}/${visual.sample_count} 张画面` : visual.status === 'not_configured' ? '视觉模型未配置' : !visual.sample_count && (event?.video_status === 'expired' || ['evidence_expired','event_media_missing','no_event_frames'].includes(visual.reason)) ? '历史事件无可用画面' : '视觉模型调用未成功'));
      perception.append(head);
      const observations = el('div', 'agent-visual-observations');
      for (const item of visual.observations || []) {
        if (item.status !== 'success') continue;
        const details = el('details', 'agent-visual-observation');
        details.dataset.key = `visual:${item.source}:${item.offset_seconds ?? ''}`;
        details.open = opened.has(details.dataset.key);
        const label = item.source === 'event_snapshot' ? '告警截图' : item.source === 'current_camera' ? '当前画面' : `录像关键帧 · ${item.offset_seconds ?? '?'} 秒`;
        details.append(el('summary', '', `${label} · 查看原始观察`), el('p', '', item.observation));
        observations.append(details);
      }
      perception.append(observations);
      for (const item of tools) {
        const details = el('details', 'agent-tool-result');
        details.dataset.key = `tool:${item.tool}`;
        details.open = opened.has(details.dataset.key);
        const names = {get_camera_frame:'补充画面对照',get_camera_status:'检查视频源',list_reid_tracks:'查询关联轨迹',save_feedback:'保存证据引用'};
        const heading = el('summary', '', `${item.status === 'completed' ? '✓' : '○'} ${names[item.tool] || '工具协作'} · ${item.status === 'completed' ? '已完成' : '暂不可用'}`);
        heading.title = item.tool;
        details.append(heading, el('p', '', item.reason));
        if (item.tool === 'get_camera_frame' && item.result?.successful_samples) {
          details.open = true;
          details.append(el('p', 'agent-current-scope', '当前画面已完成分析 · 不能替代告警发生时的证据'));
          for (const observation of item.result.observations || []) if (observation.status === 'success') details.append(el('p','agent-current-observation',observation.observation));
        }
        const raw = el('details', 'agent-raw-result');
        raw.dataset.key = `raw:${item.tool}`; raw.open = opened.has(raw.dataset.key);
        raw.append(el('summary', '', '技术详情 · 原始返回'), el('pre', '', JSON.stringify(item.result || { error: item.error }, null, 2)));
        details.append(raw);
        perception.append(details);
      }
      const reviewState = event?.workflow === 'reviewed' ? '人工复核已完成 · 事件已归档'
        : event?.workflow === 'review_queued' ? '复核结果已提交 · 等待归档' : '最终结论待人工复核';
      const hint = tools.length ? `${tools.length} 个工具已尝试 · ${reviewState}` : `本次没有执行额外工具 · ${reviewState}`;
      perception.append(el('p', 'agent-visual-hint', hint), el('small', '', '关键帧抽样观察；当前画面与历史证据分别记录。视觉描述可能有误。'));
    }
    const visible = rows.filter((row) => !stageFilter || row.stage === stageFilter).slice(-40).reverse();
    const scroll = renderedEvent === selectedEvent ? list.scrollTop : 0;
    const fragment = document.createDocumentFragment();
    for (const row of visible) {
      const item = el('li', 'agent-timeline-item');
      item.dataset.status = row.status;
      const body = el('div', 'agent-timeline-body');
      const head = el('div', 'agent-timeline-heading');
      const date = el('time', '', timeText(row.ts));
      date.dateTime = new Date(row.ts * 1000).toISOString();
      date.title = new Date(row.ts * 1000).toLocaleString('zh-CN');
      head.append(el('strong', '', stages[row.stage].title), el('span', 'agent-timeline-status', row.status === 'running' ? '发起执行' : statusLabels[row.status] || row.status), date);
      body.append(head, el('p', '', row.message));
      item.append(el('span', 'agent-timeline-dot'), body);
      fragment.append(item);
    }
    list.replaceChildren(fragment);
    list.scrollTop = scroll;
    renderedEvent = selectedEvent;
    const empty = byId('agentFlowEmpty');
    empty.hidden = visible.length > 0;
    empty.textContent = disabled ? 'Agent 未启用，请使用联合启动脚本启动服务。' : stageFilter && selectedEvent ? '该事件在此阶段暂无记录。' : '等待检测事件接入，协作过程将在这里实时呈现。';
    byId('agentFlowUpdated').textContent = !liveConnected ? `实时连接已断开${lastSync ? ' · 最后记录 '+timeText(lastSync) : ''}` : paused ? '已暂停展示 · 后台继续接收' : lastSync ? `最近同步 ${timeText(lastSync)} · 最新记录在前` : '等待同步';
  }

  function scheduleRender() {
    if (!renderPending && !paused) {
      renderPending = true;
      requestAnimationFrame(() => { renderPending = false; if (!paused) render(); });
    }
  }
  function accept(entry) {
    if (!Number.isInteger(entry.seq) || !stages[entry.stage]) return;
    records.set(entry.seq, entry);
    window.dispatchEvent(new CustomEvent('monitor-agent-activity', {detail:entry}));
    while (records.size > 300) records.delete(records.keys().next().value);
    lastSync = Date.now() / 1000;
    if (!events.has(entry.event_id)) loadSelectedEvent(entry.event_id);
    if (![...camera.options].some((option) => option.value === entry.camera_id)) {
      const option = el('option', '', entry.camera_id);
      option.value = entry.camera_id;
      camera.append(option);
    }
    scheduleRender();
  }
  async function loadSelectedEvent(id) {
    if (detailRequests.has(id)) return;
    detailRequests.add(id);
    try {
      const response = await fetch(`/api/agent/events/${encodeURIComponent(id)}`, { cache: 'no-store' });
      if (!response.ok) return;
      const data = await response.json();
      if (data.alert) events.set(id, data.alert);
      if (id === selectedEvent) scheduleRender();
    } catch (_) { /* Keep the execution records available when detail lookup fails. */ }
    finally { detailRequests.delete(id); }
  }
  async function loadMetadata() {
    if (metadataLoading || window.monitorBackendOnline === false) return;
    metadataLoading = true;
    try {
      const response = await fetch('/api/alerts?limit=200', { cache: 'no-store' });
      if (!response.ok) return;
      const data = await response.json();
      // The worker may be processing retained evidence older than this catalog.
      // Preserve metadata for the visible execution records instead of losing
      // the occurrence date and analysis on each ten-second catalog refresh.
      const visibleIds = new Set([...records.values()].map(row => row.event_id));
      const catalogIds = new Set((data.alerts || []).map(event => event.id));
      for (const id of events.keys()) if (!visibleIds.has(id) && !catalogIds.has(id)) events.delete(id);
      for (const event of data.alerts || []) events.set(event.id, event);
      window.dispatchEvent(new CustomEvent('monitor-event-catalog', {detail:data.alerts || []}));
      for (const option of camera.options) {
        if (!option.value) continue;
        const metadata = [...events.values()].find((event) => event.camera_id === option.value);
        option.textContent = cameraLabel(metadata, option.value);
      }
      scheduleRender();
      if (selectedEvent && !catalogIds.has(selectedEvent)) loadSelectedEvent(selectedEvent);
    } catch (_) { /* Live records still work without alert metadata. */ }
    finally { metadataLoading = false; }
  }
  function connect() {
    if (window.monitorBackendOnline === false) return;
    source?.close();
    source = new EventSource('/api/agent/flow/stream');
    source.addEventListener('ready', (event) => {
      if (window.monitorBackendOnline === false) return;
      disabled = !JSON.parse(event.data).enabled;
      liveConnected = !disabled;
      connection.textContent = disabled ? 'Agent 未启用' : '实时协作已连接';
      connection.dataset.connected = String(!disabled);
      if (disabled) source.close();
      scheduleRender();
    });
    source.addEventListener('decision', (event) => {
      try { accept(JSON.parse(event.data)); } catch (_) { /* Ignore malformed messages. */ }
    });
    source.onerror = () => {
      markOffline();
    };
  }
  function markOffline() {
    liveConnected = false;
    connection.textContent = '已断开 · 历史记录';
    connection.dataset.connected = 'false';
    render();
  }
  window.addEventListener('monitor-backend-change', (event) => {
    if (event.detail.online) { connect(); loadMetadata(); }
    else { source?.close(); markOffline(); }
  });
  camera.addEventListener('change', () => { stageFilter = ''; render(); if (!byId('agentRequests').hidden) loadRequests(); });
  byId('agentFollowLatest').addEventListener('click', () => { followLatest = !followLatest; render(); });
  byId('agentStageReset').addEventListener('click', () => { stageFilter = ''; render(); });
  byId('agentOpenReview').addEventListener('click', () => { if (selectedEvent) openReview(selectedEvent); });
  byId('agentFlowPause').addEventListener('click', (event) => {
    paused = !paused;
    event.currentTarget.textContent = paused ? '继续更新' : '暂停更新';
    event.currentTarget.setAttribute('aria-pressed', String(paused));
    byId('agentFlowUpdated').textContent = !liveConnected ? '实时连接已断开 · 历史记录' : paused ? '已暂停展示 · 后台继续接收' : '';
    if (!paused) render();
  });
  byId('agentFlowCollapse').addEventListener('click', (event) => {
    const body = byId('agentFlowBody');
    body.hidden = !body.hidden;
    event.currentTarget.textContent = body.hidden ? '展开' : '收起';
    event.currentTarget.setAttribute('aria-expanded', String(!body.hidden));
  });
  async function loadRequests() {
    if (requestLoading) return;
    requestLoading = true;
    const target = byId('agentRequestsList');
    try {
      const response = await fetch('/api/agent/retraining-requests', { cache: 'no-store' });
      if (!response.ok) throw new Error('unavailable');
      const data = await response.json();
      target.replaceChildren();
      const requests = data.requests.filter((request) => !camera.value || request.payload.camera_id === camera.value);
      for (const request of requests) {
        const item = el('li', 'agent-request-card');
        const head = el('div', 'agent-request-card-head');
        const annotationStatus = request.annotation_status || request.status;
        const labels = {pending_annotation:'待标注',draft:'标注草稿',annotated:'已标注',excluded:'已排除',evidence_expired:'证据已过期'};
        head.append(el('strong', '', request.payload.camera_id), el('span', '', request.media_availability?.available === false ? '证据不可用' : labels[annotationStatus] || '待核验'));
        item.append(head, el('p', '', annotationStatus === 'annotated' ? '人工标注已保存，可在样本迭代中导出。' : annotationStatus === 'excluded' ? '已排除，不进入训练数据导出。' : request.payload.review_decision === 'confirmed' ? '已确认告警 · 待补充训练标注' : '已驳回告警 · 可供误报样本标注'));
        const button = el('button', '', `查看事件 ${request.event_id} ↗`);
        button.type = 'button';
        button.addEventListener('click', () => openReview(request.event_id));
        item.append(button);
        target.append(item);
      }
      if (!requests.length) target.append(el('li', 'agent-request-empty', '暂无重训请求。人工确认或驳回且有可用证据的事件，经回流后生成候选。'));
    } catch (_) { target.replaceChildren(el('li', 'agent-request-empty', '重训请求暂时无法读取，请稍后重试。')); }
    finally { requestLoading = false; }
  }
  window.addEventListener('monitor-annotation-saved', () => { if (!byId('agentRequests').hidden) loadRequests(); });
  byId('agentRequestsToggle').addEventListener('click', (event) => {
    const panel = byId('agentRequests');
    panel.hidden = !panel.hidden;
    event.currentTarget.setAttribute('aria-expanded', String(!panel.hidden));
    if (!panel.hidden) loadRequests();
  });
  setInterval(() => {
    if (window.monitorBackendOnline === false) return;
    if (disabled) connect();
    if (!document.hidden) {
      loadMetadata();
      if (!byId('agentRequests').hidden) loadRequests();
    }
  }, 10000);
  window.addEventListener('pagehide', () => source?.close());
  window.addEventListener('pageshow', (event) => { if (event.persisted) connect(); });
  render();
  connect();
  loadMetadata();
})();
