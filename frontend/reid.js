'use strict';

(() => {
  const colors = ['#6ac8d8', '#a6a0ef', '#e1b16d', '#71c9a5', '#e394b4', '#77a9e4'];
  window.reidColor = (id) => colors[(Number(String(id).split('-')[1]) || 0) % colors.length];
  const byId = (id) => document.getElementById(id);
  const camera = byId('reidCamera');
  let identities = [];
  let selected = null;
  let cameraNames = {};
  let crossOnly = false;
  let loading = false;
  let connected = false;
  let lastSynced = null;
  const node = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text != null) el.textContent = text;
    return el;
  };
  const formatTime = (stamp) => new Date(stamp * 1000).toLocaleTimeString('zh-CN', { hour12: false });
  const cameraName = (id) => /^\d+$/.test(cameraNames[id] || '') ? `摄像头 ${cameraNames[id]}` : cameraNames[id] || id;

  function render() {
    const shown = identities.filter((item) => !crossOnly || item.camera_count > 1);
    if (!shown.some((item) => item.id === selected)) selected = shown[0]?.id || null;
    byId('reidStats').replaceChildren();
    for (const [label, count] of [['当前列表', identities.length], ['跨镜候选', identities.filter((item) => item.camera_count > 1).length], [connected ? '最近活跃' : '实时连接', connected ? identities.filter((item) => item.active).length : 0]]) {
      const el = node('span', 'reid-stat');
      el.append(node('strong', '', count), document.createTextNode(label));
      byId('reidStats').append(el);
    }
    const gallery = byId('reidIdentities');
    const scroll = gallery.scrollTop;
    const images = new Map([...gallery.querySelectorAll('[data-identity]')].map((card) => [card.dataset.identity, card.querySelector('img')]));
    gallery.replaceChildren();
    for (const item of shown) {
      const button = node('button', 'reid-person');
      button.dataset.identity = item.id;
      button.type = 'button';
      button.classList.toggle('selected', item.id === selected);
      button.setAttribute('aria-pressed', String(item.id === selected));
      button.style.setProperty('--identity-color', window.reidColor(item.id));
      const image = images.get(item.id) || node('img', 'reid-thumbnail');
      const imageURL = item.thumbnail + `?v=${Math.floor(item.last_seen/5)}`;
      if (image.getAttribute('src') !== imageURL) image.src = imageURL;
      image.alt = `${item.id} 最近外观`;
      image.loading = 'eager';
      const copy = node('span', 'reid-person-copy');
      copy.append(node('strong', '', item.id), node('span', '', `${cameraName(item.last_camera)} · ${item.camera_count} 路镜头`), node('small', '', `${connected && item.active ? '最近活跃' : '最后记录'} ${formatTime(item.last_seen)}`));
      button.append(image, copy, node('span', item.camera_count > 1 ? 'reid-cross-tag' : 'reid-single-tag', item.camera_count > 1 ? '跨镜候选' : '单镜轨迹'));
      button.addEventListener('click', () => { selected = item.id; render(); });
      gallery.append(button);
    }
    gallery.scrollTop = scroll;
    if (!shown.length) gallery.append(node('p', 'reid-empty', crossOnly ? '暂无跨镜候选，目标满足外观与时间条件后会出现在这里。' : '正在采集人体外观，连续有效采样后生成匿名 ID。'));
    const item = shown.find((entry) => entry.id === selected);
    const detail = byId('reidDetail');
    detail.replaceChildren();
    byId('reidDetailTitle').textContent = item ? `${item.id} · 出现记录` : '跨镜出现记录';
    byId('reidDetailState').textContent = item ? `${connected ? '' : '历史记录 · '}已出现在 ${item.camera_count} 路镜头` : '';
    if (!item) {
      const placeholder = node('div', 'reid-placeholder');
      placeholder.append(node('span', '', '◎'), node('p', '', '选择一个匿名目标，查看它在各个镜头中的出现记录。'));
      detail.append(placeholder);
      return;
    }
    const summary = node('div', 'reid-target-summary');
    const badge = node('span', 'reid-target-id', item.id);
    badge.style.color = window.reidColor(item.id);
    summary.append(badge, node('span', '', `首次记录 ${new Date(item.first_seen*1000).toLocaleString('zh-CN', {hour12:false})}`), node('span', '', '人体外观候选关联'));
    detail.append(summary);
    const visits = [];
    for (const visit of item.visits) {
      const prev = visits.at(-1);
      if (prev && prev.camera_id === visit.camera_id && visit.started_at-prev.last_seen <= 6) prev.last_seen = visit.last_seen;
      else visits.push({...visit});
    }
    const route = node('div', 'reid-route');
    route.setAttribute('aria-label', '摄像头出现顺序');
    for (const [i, visit] of visits.entries()) {
      if (i) route.append(node('span', 'reid-route-arrow', '→'));
      const stop = node('span', 'reid-route-stop');
      stop.append(node('strong', '', cameraName(visit.camera_id)), node('small', '', formatTime(visit.started_at)));
      route.append(stop);
    }
    detail.append(route);
    const timeline = node('ol', 'reid-timeline');
    for (const visit of visits.slice().reverse()) {
      const row = node('li', 'reid-visit');
      const head = node('div', 'reid-visit-heading');
      head.append(node('strong', '', cameraName(visit.camera_id)), node('time', '', `${formatTime(visit.started_at)} — ${formatTime(visit.last_seen)}`));
      const label = visit.association === 'cross_camera_candidate' ? '跨镜外观候选' : visit.association === 'reappearance' ? '本镜再次出现' : '首次建立轨迹';
      row.append(head, node('p', '', label + (visit.similarity != null ? ` · 余弦相似度 ${visit.similarity.toFixed(3)}` : '')));
      timeline.append(row);
    }
    detail.append(timeline);
  }
  async function refresh() {
    if (loading || document.hidden || window.monitorBackendOnline === false) return;
    loading = true;
    const requestCamera = camera.value;
    try {
      const [statusResponse, identityResponse] = await Promise.all([
        fetch('/api/reid/status', {cache:'no-store'}),
        fetch(`/api/reid/identities?limit=30${requestCamera ? '&camera_id='+encodeURIComponent(requestCamera) : ''}`, {cache:'no-store'}),
      ]);
      if (!statusResponse.ok || !identityResponse.ok) throw new Error('unavailable');
      const status = await statusResponse.json();
      const data = await identityResponse.json();
      if (camera.value !== requestCamera || window.monitorBackendOnline === false) return;
      const pinned = selected;
      if (pinned && !data.identities.some((item) => item.id === pinned)) {
        try {
          const detailResponse = await fetch(`/api/reid/identities/${encodeURIComponent(pinned)}`, {cache:'no-store'});
          if (detailResponse.ok) {
            const detail = (await detailResponse.json()).identity;
            if (selected === pinned && (!requestCamera || detail.visits.some((visit) => visit.camera_id === requestCamera))) data.identities.push(detail);
          }
        } catch (_) { /* A missing historical record does not disconnect the live list. */ }
      }
      if (camera.value !== requestCamera || window.monitorBackendOnline === false) return;
      identities = data.identities;
      window.dispatchEvent(new CustomEvent('monitor-reid-summary', {detail:{total:identities.length,cross:identities.filter((item)=>item.camera_count>1).length}}));
      connected = true;
      lastSynced = Date.now()/1000;
      cameraNames = data.cameras || {};
      for (const [id, name] of Object.entries(cameraNames)) {
        if (![...camera.options].some((option) => option.value === id)) {
          const option = node('option', '', cameraName(id));
          option.value = id;
          camera.append(option);
        }
      }
      byId('reidStatus').textContent = !status.enabled ? '未启用' : status.ready ? '外观模型运行中' : '模型暂不可用';
      byId('reidStatus').dataset.ready = String(status.ready);
      byId('reidModel').textContent = !status.enabled ? '外观追踪尚未启用' : status.ready ? '外观特征模型运行中 · 匿名关联需人工核验' : '外观模型暂不可用';
      render();
    } catch (_) {
      markOffline();
    } finally {
      loading = false;
      if (camera.value !== requestCamera) refresh();
    }
  }
  function markOffline() {
    connected = false;
    byId('reidStatus').textContent = '已断开 · 历史记录';
    byId('reidStatus').dataset.ready = 'false';
    byId('reidModel').textContent = lastSynced ? `实时采样已停止 · 最近同步 ${formatTime(lastSynced)}` : '实时采样已停止';
    render();
  }
  window.addEventListener('monitor-backend-change', (event) => {
    if (event.detail.online) refresh();
    else markOffline();
  });
  camera.addEventListener('change', () => { selected = null; refresh(); });
  byId('reidCrossOnly').addEventListener('click', (event) => {
    crossOnly = !crossOnly;
    event.currentTarget.setAttribute('aria-pressed', String(crossOnly));
    render();
  });
  byId('reidCollapse').addEventListener('click', (event) => {
    const body = byId('reidBody');
    body.hidden = !body.hidden;
    event.currentTarget.textContent = body.hidden ? '展开' : '收起';
    event.currentTarget.setAttribute('aria-expanded', String(!body.hidden));
  });
  refresh();
  setInterval(refresh, 3000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
})();
