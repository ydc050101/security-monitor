'use strict';

const gridEl = document.getElementById('grid');
const summaryEl = document.getElementById('summary');
const clockEl = document.getElementById('clock');
const alertBarEl = document.getElementById('alertBar');
const alertTextEl = document.getElementById('alertText');
const alertToggleEl = document.getElementById('alertToggle');
const detectionToggleEl = document.getElementById('detectionToggle');
const alertPanelEl = document.getElementById('alertPanel');
const alertListEl = document.getElementById('alertList');
let backendOnline = null;
let statusLoading = false;
window.monitorBackendOnline = null;
function setBackendAvailability(online) {
  if (backendOnline === online) return;
  const previous = backendOnline;
  backendOnline = online;
  window.monitorBackendOnline = online;
  document.body.dataset.backend = online ? 'online' : 'offline';
  document.getElementById('backendOffline').hidden = online;
  const server = document.getElementById('serverStatus');
  server.textContent = online ? '后端已连接' : '后端离线';
  server.dataset.online = String(online);
  if (!online) {
    players.forEach((player) => player.suspendBackend());
    alertBarEl.hidden = true;
    reviewEnabled = false;
    if (reviewDialog.open) {
      reviewForm.hidden = true;
      reviewFeedback.textContent = '后端已断开，复核提交暂不可用。';
    }
  } else if (previous === false) {
    players.forEach((player) => player.resumeBackend());
    if (!players.size) loadCameras();
    loadAlerts();
  }
  updateSummary();
  window.dispatchEvent(new CustomEvent('monitor-backend-change', { detail: { online } }));
}
async function updateAgentStatus() {
  if (statusLoading) return;
  statusLoading = true;
  const label = document.getElementById('agentStatus');
  try {
    const response = await fetch('/api/agent/status', { cache: 'no-store', signal: AbortSignal.timeout(3000) });
    if (!response.ok) throw new Error('status unavailable');
    const status = await response.json();
    setBackendAvailability(true);
    window.monitorAgentHealth = status;
    label.textContent = !status.enabled ? 'Agent 未启用'
      : status.worker !== 'running' ? 'Agent 离线'
      : !status.a2a ? 'Agent 运行中 · 协作离线' : 'Agent 就绪';
    if (status.enabled && status.worker === 'running') {
      const llm = status.llm;
      label.textContent += !llm?.configured ? ' · LLM 未配置'
        : llm.last_call?.status === 'success' ? ' · LLM 已响应'
        : llm.last_call?.status === 'unavailable' ? ' · LLM 调用失败' : ' · LLM 待调用';
      const vision = status.vision;
      label.textContent += !vision?.configured ? ' · 视觉未配置'
        : vision.last_call?.status === 'success' ? ' · 视觉已读图'
        : vision.last_call?.status === 'unavailable' ? ' · 视觉调用失败' : ' · 视觉待事件';
    }
    label.title = label.textContent;
    label.textContent = !status.enabled ? 'Agent 未启用' : status.worker !== 'running' ? 'Agent 离线'
      : !status.a2a ? 'Agent 协作异常' : !status.llm?.configured ? 'Agent 规则模式'
      : !status.vision?.configured ? 'Agent 视觉未配置'
      : status.llm?.last_call?.status === 'unavailable' || status.vision?.last_call?.status === 'unavailable' ? 'Agent 模型异常' : 'Agent 就绪';
    label.dataset.ready = String(label.textContent === 'Agent 就绪');
  } catch (_) {
    setBackendAvailability(false);
    label.textContent = 'Agent 已断开';
    label.title = '后端离线，模型与 Agent 状态不可用';
    label.dataset.ready = 'false';
  } finally { statusLoading = false; }
}
updateAgentStatus();
setInterval(updateAgentStatus, 3000);
const reviewDialog = document.getElementById('alertReview');
const reviewForm = document.getElementById('alertReviewForm');
const reviewFeedback = document.getElementById('alertReviewFeedback');
let reviewEnabled = false;
let openReviewId = null;

const REVIEW_STATUS = {
  queued: '等待 Agent 分析',
  waiting_review: '待人工复核',
  review_queued: '已提交复核',
  reviewed: '复核完成',
  failed: 'Agent 分析失败',
};

const REVIEW_DECISION = {
  confirmed: '确认告警',
  dismissed: '驳回告警',
  insufficient: '证据不足',
};

const DEVICE_FINDING = {
  online: '检测源在线',
  snapshot: '使用抓拍',
  degraded: '检测源异常或检测未就绪',
  disabled: '检测关闭',
  unknown_camera: '未找到摄像头',
  unavailable: '诊断暂不可用',
};

const STATUS_TEXT = {
  connecting: '连接中',
  online: '在线',
  stalled: '无信号',
  offline: '离线',
  error: '异常',
};

const DUTY_TEXT = {
  unknown: '岗位检测中',
  present: '在岗',
  absent: '离岗',
  sleeping: '睡岗',
};

// 检测框跟随参数：检测结果永远对应一帧旧画面，用两路时间差把框推到“当前正在看的这一帧”，
// 所以框能贴着人走；插值压到一帧内完成，人一离开框立刻消失
const PREDICT_MS = 350;   // 时间差外推的上限，避免旧检测结果把框带到离开后
const TRACK_MIN_MS = 40;  // 插值最短时长
const TRACK_MAX_MS = 70;  // 插值最长时长，超过就跳变到位，避免框在后面慢慢追
const DETECT_SYNC_MS = 48; // 五路检测统一在这个节拍上一起落地，越小越实时
// 画布像素读回会触发 GPU/CPU 同步，生产环境默认关闭；调试时可在控制台开启。
const DEBUG_VIDEO_STATS = Boolean(window.__SECURITY_MONITOR_DEBUG__);

// COCO 17 点骨架连线
const SKELETON = [
  [5, 7], [7, 9], [6, 8], [8, 10],
  [5, 6], [5, 11], [6, 12], [11, 12],
  [11, 13], [13, 15], [12, 14], [14, 16],
  [0, 1], [0, 2], [1, 3], [2, 4], [0, 5], [0, 6],
];
// 参考常见 YOLO 姿态可视化：不同肢体使用不同高亮色，远景也能看清骨架。
const POSE_EDGE_COLORS = [
  '#ff2bd6', '#ff2bd6', '#22d3ee', '#22d3ee',
  '#ffe600', '#00f5a0', '#00f5a0', '#ffe600',
  '#ff8a00', '#ff8a00', '#8b5cf6', '#8b5cf6',
  '#f97316', '#f97316', '#38bdf8', '#38bdf8', '#a3e635', '#a3e635',
];
const POSE_POINT_COLORS = [
  '#ff2bd6', '#ff2bd6', '#ff2bd6', '#ff2bd6', '#ff2bd6',
  '#ffe600', '#22d3ee', '#ff8a00', '#22d3ee', '#ff8a00',
  '#00f5a0', '#ffe600', '#22d3ee', '#ff8a00', '#8b5cf6', '#ff8a00', '#8b5cf6',
];

const players = new Map();
let layout = 'auto';
const DETECTION_BOXES_KEY = 'security-monitor:show-detection-boxes';
const KEYPOINTS_KEY = 'security-monitor:show-keypoints';
const keypointsToggleEl = document.getElementById('keypointsToggle');
let keypointsVisible = true;
try {
  keypointsVisible = localStorage.getItem(KEYPOINTS_KEY) !== '0';
} catch (_) { /* 存储不可用时默认显示关节点 */ }
let detectionBoxesVisible = true;
try {
  detectionBoxesVisible = localStorage.getItem(DETECTION_BOXES_KEY) !== '0';
} catch (_) {
  /* 隐私模式或禁用存储时使用默认值 */
}

const overlayStyleEl = document.getElementById('overlayStyle');
let overlayStyle = 'original';
try {
  const saved = localStorage.getItem('security-monitor:overlay-style-v2');
  if (['original','clean','alerts','detail'].includes(saved)) overlayStyle = saved;
} catch (_) { /* Use a readable default if storage is unavailable. */ }
function updateDetectionToggle() {
  if (!detectionToggleEl) return;
  detectionToggleEl.classList.toggle('active', detectionBoxesVisible);
  detectionToggleEl.setAttribute('aria-pressed', String(detectionBoxesVisible));
  detectionToggleEl.textContent = detectionBoxesVisible ? '隐藏标记' : '显示标记';
  detectionToggleEl.title = '只改变画面标记，后台检测与告警继续运行';
  if (keypointsToggleEl) {
    keypointsToggleEl.classList.toggle('active', keypointsVisible);
    keypointsToggleEl.setAttribute('aria-pressed', String(keypointsVisible));
    keypointsToggleEl.textContent = keypointsVisible ? '关节点 开' : '关节点 关';
    keypointsToggleEl.title = '控制原始、详细模式中的骨架与关节点；后台检测与告警继续运行';
  }
  if (overlayStyleEl) overlayStyleEl.value = overlayStyle;
  document.body.dataset.overlayStyle = overlayStyle;
  const hint = document.getElementById('overlayHint');
  if (hint) hint.textContent = !detectionBoxesVisible ? '标记已隐藏 · 后台检测与告警继续运行'
    : {original:`原始样式 · 完整人员框、${keypointsVisible ? '彩色骨架' : '关节点已隐藏'}与岗位标记`,clean:'简洁模式 · 隐藏骨架、分数与正常岗位框',alerts:'仅异常 · 显示异常人员与岗位，普通目标不叠加',detail:`详细模式 · ${keypointsVisible ? '显示骨架' : '关节点已隐藏'}、置信度与岗位区域`}[overlayStyle];
  players.forEach((player) => player.drawOverlay());
}
if (overlayStyleEl) overlayStyleEl.addEventListener('change', () => {
  overlayStyle = ['original','clean','alerts','detail'].includes(overlayStyleEl.value) ? overlayStyleEl.value : 'original';
  try { localStorage.setItem('security-monitor:overlay-style-v2', overlayStyle); } catch (_) {}
  updateDetectionToggle();
});
window.addEventListener('resize', () => players.forEach((player) => player.drawOverlay()));

function setDetectionBoxesVisible(visible) {
  detectionBoxesVisible = Boolean(visible);
  try {
    localStorage.setItem(DETECTION_BOXES_KEY, detectionBoxesVisible ? '1' : '0');
  } catch (_) {
    /* 存储不可用时仍保持当前页面的开关状态 */
  }
  updateDetectionToggle();
}

updateDetectionToggle();

/* ---------------- 单路画面 ---------------- */
class CameraPlayer {
  constructor(camera) {
    this.camera = camera;
    this.tile = document.createElement('article');
    this.tile.className = 'tile';
    this.tile.dataset.id = camera.id;
    this.tile.dataset.state = 'connecting';
    this.tile.innerHTML = `
      <canvas class="video"></canvas>
      <canvas class="overlay"></canvas>
      <div class="tile-head">
        <span class="cam-name">${escapeHtml(camera.name)}</span>
        <span class="cam-id">${escapeHtml(camera.id)}</span>
        <button class="roi-btn" type="button" title="逐岗位编辑区域、编号与班次">岗位排班</button>
      </div>
      <span class="pill" data-state="connecting">连接中</span>
      <span class="duty" data-state="unknown">检测启动中</span>
      <span class="fps">0 fps</span>
      <div class="splash">
        <div class="spinner"></div>
        <p class="splash-text">正在连接视频流…</p>
      </div>`;

    this.canvas = this.tile.querySelector('canvas.video');
    this.ctx = this.canvas.getContext('2d', { alpha: false });
    this.overlay = this.tile.querySelector('canvas.overlay');
    this.octx = this.overlay.getContext('2d');
    this.pill = this.tile.querySelector('.pill');
    this.dutyEl = this.tile.querySelector('.duty');
    this.roiBtn = this.tile.querySelector('.roi-btn');
    this.fpsEl = this.tile.querySelector('.fps');
    this.splash = this.tile.querySelector('.splash');
    this.splashText = this.tile.querySelector('.splash-text');

    this.ws = null;
    this.latest = null;
    this.decoding = false;
    this.frameTimes = [];
    this.lastFrameAt = 0;
    this.wasOnline = false;
    this.retryDelay = 1000;
    this.retryTimer = null;
    this.paused = false;
    this.closed = false;
    this.detect = null;
    this.pendingDetect = null;
    this.detectAt = 0;
    this.alertedKind = '';
    this.roi = [0, 0, 1, 1];
    this.roiMode = false;
    this.roiDrag = null;
    // 检测框轨迹插值：两次检测之间让框连续移动，避免一跳一跳
    this.tracks = new Map();
    this.overlayRaf = 0;

    // 低延迟通道（WebCodecs + H.264 直通）
    this.mode = '';
    this.sourceMode = camera.mode || '';
    this.decoder = null;
    this.sps = null;
    this.pps = null;
    this.au = [];
    this.hasSlice = false;
    this.isKey = false;
    this.ts = 0;
    this.liveDecoded = 0;
    this.liveErrors = 0;
    this.liveAttempts = 0;
    this.liveEverDecoded = false;
    this.needKey = false;
    this.liveTimer = null;
    this.liveRetryTimer = null;
    this.liveProbeTimer = null;
    this.liveProbe = null;
    this.canRetryLive = 'VideoDecoder' in window && camera.livePassthrough !== false;
    this.accessUnits = false;
    this.auServerTime = 0;
    this.frameTimestamps = new Map();
    this.latT = 0;
    // 当前已画出来的那一帧的服务端时刻(ms)，检测框按它的时间差外推，才能贴住画面里的人
    this.frameT = 0;
    this.pipelineLat = 0;
    this.useMjpeg = !this.canRetryLive;

    this.tile.addEventListener('dblclick', () => {
      if (!this.roiMode) this.toggleFullscreen();
    });
    this.roiBtn.addEventListener('click', (ev) => {
      ev.stopPropagation();
      window.dispatchEvent(new CustomEvent('monitor-edit-workstations',{detail:this.camera.id}));
    });

    this.overlay.addEventListener('pointerdown', (ev) => this.onRoiPointerDown(ev));
    this.overlay.addEventListener('pointermove', (ev) => this.onRoiPointerMove(ev));
    this.overlay.addEventListener('pointerup', (ev) => this.onRoiPointerUp(ev));
    this.overlay.addEventListener('pointercancel', () => {
      this.roiDrag = null;
      this.drawOverlay();
    });
    this.fpsTimer = setInterval(() => this.tick(), 1000);
    if (window.monitorBackendOnline === false) this.suspendBackend();
    else this.start();
  }

  get element() {
    return this.tile;
  }

  start() {
    if (this.closed || this.paused || this.backendSuspended || window.monitorBackendOnline === false) return;
    if (this.useMjpeg) this.connectMjpeg();
    else this.connectLive();
  }

  connectMjpeg() {
    if (this.closed || this.paused) return;
    this.mode = 'mjpeg';
    this.closeDecoder();
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const ws = new WebSocket(`${proto}://${location.host}/ws/cameras/${encodeURIComponent(this.camera.id)}`);
    ws.binaryType = 'arraybuffer';
    this.ws = ws;
    this.wasOnline = false;
    this.lastFrameAt = 0;
    this.setStatus('connecting');

    ws.onmessage = (ev) => {
      if (typeof ev.data === 'string') {
        this.handleText(ev.data);
        return;
      }
      this.onFrame(ev.data);
    };

    ws.onclose = () => {
      if (this.ws === ws) this.ws = null;
      if (this.closed || this.paused) return;
      this.wasOnline = false;
      this.setStatus('offline');
      this.scheduleRetry();
    };

    ws.onerror = () => {
      try {
        ws.close();
      } catch (_) {
        /* noop */
      }
    };
    this.scheduleLiveProbe();
  }

  handleText(text) {
    try {
      const msg = JSON.parse(text);
      if (msg.type === 'status') this.onServerStatus(msg);
      else if (msg.type === 'detect') this.pendingDetect = msg;
      else if (msg.type === 'meta') this.onMeta(msg);
      else if (msg.type === 'f') this.latT = msg.t; // 每帧服务端发出时刻，用于量管线延迟
    } catch (_) {
      /* 忽略非法消息 */
    }
  }

  /* ---------- 低延迟通道：H.264 直通 + WebCodecs ---------- */
  connectLive() {
    if (this.closed || this.paused) return;
    this.stopLiveProbe();
    this.mode = 'live';
    this.sps = null;
    this.pps = null;
    this.au = [];
    this.hasSlice = false;
    this.liveErrors = 0;
    this.liveDecoded = 0;
    this.liveEverDecoded = false;
    this.accessUnits = false;
    this.auServerTime = 0;
    this.frameTimestamps.clear();
    this.latT = 0;
    this.frameT = 0;
    this.pipelineLat = 0;
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const ws = new WebSocket(`${proto}://${location.host}/ws/live/${encodeURIComponent(this.camera.id)}`);
    ws.binaryType = 'arraybuffer';
    this.ws = ws;
    this.wasOnline = false;
    this.lastFrameAt = 0;
    this.setStatus('connecting');

    this.liveAttempts += 1;
    clearTimeout(this.liveTimer);
    // 多路同时启动时，服务端 + 解码器准备可能要十几秒，给足 20 秒再回退
    this.liveTimer = setTimeout(() => {
      if (!this.closed && !this.paused && this.liveDecoded === 0) this.fallbackToMjpeg();
    }, 20000);

    ws.onmessage = (ev) => {
      if (typeof ev.data === 'string') {
        const msg = (() => {
          try {
            return JSON.parse(ev.data);
          } catch (_) {
            return null;
          }
        })();
        if (msg && msg.type === 'meta' && msg.lowLatency === false) {
          this.handleText(ev.data);
          this.fallbackToMjpeg();
          return;
        }
        if (msg && msg.type === 'status' && msg.state === 'error') {
          this.handleText(ev.data);
          this.fallbackToMjpeg();
          return;
        }
        this.handleText(ev.data);
        return;
      }
      this.onNal(new Uint8Array(ev.data));
    };

    ws.onclose = () => {
      if (this.ws === ws) this.ws = null;
      if (this.closed || this.paused) return;
      this.wasOnline = false;
      this.setStatus('offline');
      if (!this.liveEverDecoded && this.liveAttempts >= 2) this.fallbackToMjpeg();
      else this.scheduleRetry();
    };

    ws.onerror = () => {
      try {
        ws.close();
      } catch (_) {
        /* noop */
      }
    };
  }

  fallbackToMjpeg() {
    if (this.useMjpeg) return;
    this.useMjpeg = true;
    clearTimeout(this.liveTimer);
    this.closeWs();
    this.closeDecoder();
    this.connectMjpeg();
  }

  // 抓拍画面保持显示的同时探测 RTSP；只有视频流恢复后才切回直通。
  scheduleLiveProbe() {
    if (!this.canRetryLive || this.closed || this.paused || !this.useMjpeg || this.liveProbe || this.liveRetryTimer) return;
    this.liveRetryTimer = setTimeout(() => {
      this.liveRetryTimer = null;
      if (!this.canRetryLive || this.closed || this.paused || !this.useMjpeg) return;
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      const ws = new WebSocket(`${proto}://${location.host}/ws/live/${encodeURIComponent(this.camera.id)}`);
      this.liveProbe = ws;
      this.liveProbeTimer = setTimeout(() => ws.close(), 10000);
      ws.onmessage = (ev) => {
        if (typeof ev.data !== 'string') return;
        let msg;
        try { msg = JSON.parse(ev.data); } catch (_) { return; }
        if ((msg.type === 'status' && msg.state === 'online') ||
            (msg.type === 'meta' && msg.lowLatency && msg.camera && msg.camera.online)) {
          this.stopLiveProbe();
          if (this.closed || this.paused || !this.useMjpeg) return;
          this.useMjpeg = false;
          this.liveAttempts = 0;
          this.closeWs();
          this.connectLive();
        } else if ((msg.type === 'status' && msg.state === 'error') ||
                   (msg.type === 'meta' && msg.lowLatency === false)) {
          ws.close();
        }
      };
      ws.onerror = () => ws.close();
      ws.onclose = () => {
        if (this.liveProbe !== ws) return;
        this.liveProbe = null;
        clearTimeout(this.liveProbeTimer);
        this.liveProbeTimer = null;
        this.scheduleLiveProbe();
      };
    }, 30000);
  }

  stopLiveProbe() {
    clearTimeout(this.liveRetryTimer);
    clearTimeout(this.liveProbeTimer);
    this.liveRetryTimer = null;
    this.liveProbeTimer = null;
    const ws = this.liveProbe;
    this.liveProbe = null;
    if (ws) { ws.onclose = null; ws.onerror = null; ws.onmessage = null; ws.close(); }
  }

  onNal(data) {
    // 服务端按完整访问单元聚合后再发送，一个 WebSocket 消息可能包含多个 NAL。
    // 逐个交给原有组帧逻辑，兼容单 NAL 和聚合帧两种输入。
    const nals = splitAnnexB(data);
    for (const nal of nals) this.onNalUnit(nal);
    if (this.accessUnits && this.hasSlice) this.flushAu();
  }

  onNalUnit(data) {
    let off = 0;
    if (data.length >= 4 && data[0] === 0 && data[1] === 0 && data[2] === 0 && data[3] === 1) off = 4;
    else if (data.length >= 3 && data[0] === 0 && data[1] === 0 && data[2] === 1) off = 3;
    else return;
    const type = data[off] & 0x1f;
    const payload = data.subarray(off);
    if (type === 7) {
      this.sps = payload;
      return;
    }
    if (type === 8) {
      this.pps = payload;
      return;
    }
    if (type === 9 || type === 6) return;
    if (type === 1 || type === 5) {
      // 一帧可能被编码成多个 slice NAL，first_mb_in_slice == 0 才是新帧起点
      const firstMb = readUE(payload, 8);
      // 只有明确读到 first_mb_in_slice=0 才开始新帧。解析失败时继续
      // 累积当前访问单元，避免把一个多 slice 帧拆坏导致解码器回退。
      if (this.hasSlice && firstMb === 0) this.flushAu();
      if (!this.hasSlice) {
        this.isKey = type === 5;
        this.auServerTime = this.latT;
      }
      this.au.push({ type, payload });
      this.hasSlice = true;
      return;
    }
    this.au.push({ type, payload });
  }

  initDecoder() {
    const sps = this.sps;
    const pps = this.pps;
    const avcC = new Uint8Array([
      1, sps[1], sps[2], sps[3], 0xff, 0xe1,
      sps.length >> 8, sps.length & 255, ...sps,
      1, pps.length >> 8, pps.length & 255, ...pps,
    ]);
    const hex = (v) => v.toString(16).toUpperCase().padStart(2, '0');
    const codec = `avc1.${hex(sps[1])}${hex(sps[2])}${hex(sps[3])}`;
    this.decoder = new VideoDecoder({
      output: (frame) => this.drawVideoFrame(frame),
      error: (err) => {
        this.liveErrors += 1;
        this.needKey = true; // 解码器出错后必须从关键帧重新开始
        console.warn(`[${this.camera.id}] 解码错误`, err);
        if (this.liveErrors > 15 && this.liveDecoded === 0) this.fallbackToMjpeg();
      },
    });
    // 不要强制 prefer-hardware：部分浏览器没有 H.264 硬解时会异步报
    // Unsupported configuration，导致整条直通通道回退。交给浏览器自己选。
    this.decoder.configure({ codec, description: avcC, optimizeForLatency: true });
    // configure 之后第一个 chunk 必须是关键帧
    this.needKey = true;
  }

  flushAu() {
    const au = this.au;
    const hasSlice = this.hasSlice;
    const isKey = this.isKey;
    const serverTime = this.auServerTime;
    this.au = [];
    this.hasSlice = false;
    this.auServerTime = 0;
    if (!hasSlice || !this.sps || !this.pps) return;
    if (!this.decoder) {
      if (!isKey) return; // 从流中间接入，先等到 IDR
      this.initDecoder();
    }
    // 解码器被浏览器关闭（出错/切通道）后不能再 decode
    if (this.decoder.state !== 'configured') return;
    if (this.needKey && !isKey) return;

    const payloads = au.filter((n) => n.type !== 7 && n.type !== 8).map((n) => n.payload);
    if (!payloads.length) return;
    // 浏览器解码跟不上摄像头时主动丢弃 delta 帧，避免 WebCodecs 内部队列
    // 越积越长造成延迟不断增长；等下一个关键帧恢复即可。
    if (this.decoder.decodeQueueSize > 3 && !isKey) {
      this.needKey = true;
      return;
    }
    let total = 0;
    for (const p of payloads) total += 4 + p.length;
    const out = new Uint8Array(total);
    let pos = 0;
    for (const p of payloads) {
      const len = p.length;
      out[pos] = len >>> 24;
      out[pos + 1] = (len >>> 16) & 255;
      out[pos + 2] = (len >>> 8) & 255;
      out[pos + 3] = len & 255;
      pos += 4;
      out.set(p, pos);
      pos += len;
    }
    try {
      this.frameTimestamps.set(this.ts, serverTime);
      if (this.frameTimestamps.size > 64) this.frameTimestamps.delete(this.frameTimestamps.keys().next().value);
      this.decoder.decode(
        new EncodedVideoChunk({ type: isKey ? 'key' : 'delta', timestamp: this.ts, data: out })
      );
      this.ts += 40000;
      if (isKey) this.needKey = false;
    } catch (err) {
      this.liveErrors += 1;
      this.needKey = true;
      console.warn(`[${this.camera.id}] 解码提交失败`, err);
    }
  }

  drawVideoFrame(frame) {
    if (this.closed || this.paused || this.backendSuspended) { frame.close(); return; }
    const serverTime = this.frameTimestamps.get(frame.timestamp);
    this.frameTimestamps.delete(frame.timestamp);
    try {
      if (this.canvas.width !== frame.displayWidth || this.canvas.height !== frame.displayHeight) {
        this.canvas.width = frame.displayWidth;
        this.canvas.height = frame.displayHeight;
        this.syncOverlay();
      }
      this.ctx.drawImage(frame, 0, 0, this.canvas.width, this.canvas.height);
    } finally {
      frame.close();
    }
    this.liveDecoded += 1;
    this.liveEverDecoded = true;
    if (this.liveDecoded === 1) clearTimeout(this.liveTimer);
    // 服务端发出该帧 -> 解码画到 canvas 的耗时（不含摄像头编码与网络的一半往返）
    if (serverTime) {
      this.frameT = serverTime;
      const lat = Date.now() - serverTime;
      if (lat >= 0 && lat < 3000) {
        this.pipelineLat = this.pipelineLat
          ? Math.round(this.pipelineLat * 0.7 + lat * 0.3)
          : Math.round(lat);
      }
    }
    this.markFrame();
  }

  closeDecoder() {
    if (this.decoder) {
      try {
        this.decoder.close();
      } catch (_) {
        /* noop */
      }
      this.decoder = null;
    }
    this.au = [];
    this.hasSlice = false;
    this.auServerTime = 0;
    this.frameTimestamps.clear();
  }

  markFrame() {
    const now = performance.now();
    this.lastFrameAt = now;
    this.frameTimes.push(now);
    if (!this.wasOnline) {
      this.wasOnline = true;
      this.retryDelay = 1000;
      this.setStatus('online');
    }
  }

  onServerStatus(msg) {
    if (msg.mode) this.sourceMode = msg.mode;
    if (msg.state === 'error') {
      this.setStatus('error', msg.error);
    } else if (msg.state === 'starting') {
      this.lastFrameAt = 0;
      this.wasOnline = false;
      this.setStatus('connecting');
    }
  }

  onMeta(msg) {
    if (msg.accessUnits === true) this.accessUnits = true;
    if (msg.camera && msg.camera.mode) this.sourceMode = msg.camera.mode;
    // 仅当配置明确禁用直通时停止探测；一次抓拍回退不能永久禁用 RTSP。
    if (msg.camera && msg.camera.livePassthrough === false) {
      this.canRetryLive = false;
      this.stopLiveProbe();
    } else if (msg.camera && msg.camera.livePassthrough === true && 'VideoDecoder' in window) {
      this.canRetryLive = true;
      this.scheduleLiveProbe();
    }
    const det = msg.camera && msg.camera.detection;
    if (!det) return;
    if (Array.isArray(det.roi) && det.roi.length === 4) {
      this.roi = det.roi;
      if (this.canvas.width) this.drawOverlay();
    }
    if (!det.enabled) {
      this.setDuty('disabled', '未开启检测');
    } else if (det.error) {
      this.setDuty('disabled', '检测不可用');
    }
  }

  onDetect(d) {
    this.detect = d;
    this.detectAt = performance.now();
    if (!this.roiMode && Array.isArray(d.roi) && d.roi.length === 4) this.roi = d.roi;
    const state = d.enabled === false ? 'disabled' : (d.state || 'unknown');
    this.setDuty(state, d);
    if (d.alert) {
      const key = `${d.alert}:${d.seat ?? ''}`;
      if (key !== this.alertedKind) {
        this.alertedKind = key;
        const seat = d.seat ? `工位${d.seat} ` : '';
        emitAlert({
          camera_id: this.camera.id,
          camera_name: this.camera.name,
          kind: d.alert,
          message: `${this.camera.name} ${seat}检测到${d.alert === 'leave' ? '离岗' : '睡岗'}`,
        });
      }
    } else {
      this.alertedKind = '';
    }
    const list = Array.isArray(d.persons) && d.persons.length
      ? d.persons
      : (d.person ? [d.person] : []);
    this.syncTracks(list, performance.now());
    if (this.canvas.width) this.drawOverlay();
    this.requestOverlayFrame();
  }

  setDuty(state, detail) {
    this.tile.dataset.duty = state;
    this.dutyEl.dataset.state = state;
    if (state === 'disabled') {
      this.dutyEl.textContent = typeof detail === 'string' ? detail : '检测不可用';
      return;
    }
    if (state === 'off_duty') { this.dutyEl.textContent = detail?.workstation_count === 0 ? '尚未配置岗位' : '岗位休息 / 非值守'; return; }
    if (state === 'absent') {
      const secs = detail ? Math.round(detail.absent_seconds || 0) : 0;
      const seat = detail?.state_seat ? `工位${detail.state_seat} ` : '';
      this.dutyEl.textContent = `${seat}离岗候选 ${secs}s`;
    } else if (state === 'sleeping') {
      const secs = detail ? Math.round(detail.sleep_seconds || 0) : 0;
      const seat = detail?.state_seat ? `工位${detail.state_seat} ` : '';
      this.dutyEl.textContent = `${seat}睡岗候选 ${secs}s`;
    } else if (state === 'present') {
      this.dutyEl.textContent = DUTY_TEXT.present + (Number.isFinite(detail?.people) ? ` · ${detail.people} 人` : '');
    } else {
      this.dutyEl.textContent = typeof detail === 'string' ? detail : DUTY_TEXT.unknown;
    }
  }

  /* ---------- 岗位区域框选 ---------- */
  toggleRoi() {
    this.roiMode = !this.roiMode;
    this.tile.classList.toggle('roi-mode', this.roiMode);
    this.roiBtn.classList.toggle('active', this.roiMode);
    this.roiBtn.textContent = this.roiMode ? '取消框选' : '框选岗位';
    this.roiDrag = null;
    this.drawOverlay();
  }

  // 把鼠标坐标换算成画面内的归一化坐标（canvas 用 object-fit: contain，要扣掉留白）
  roiPoint(ev) {
    const W = this.overlay.width;
    const H = this.overlay.height;
    const rect = this.overlay.getBoundingClientRect();
    if (!W || !H || !rect.width || !rect.height) return null;
    const scale = Math.min(rect.width / W, rect.height / H);
    const dw = W * scale;
    const dh = H * scale;
    const ox = rect.left + (rect.width - dw) / 2;
    const oy = rect.top + (rect.height - dh) / 2;
    return [
      Math.min(1, Math.max(0, (ev.clientX - ox) / dw)),
      Math.min(1, Math.max(0, (ev.clientY - oy) / dh)),
    ];
  }

  onRoiPointerDown(ev) {
    if (!this.roiMode) return;
    const pt = this.roiPoint(ev);
    if (!pt) return;
    ev.preventDefault();
    this.overlay.setPointerCapture?.(ev.pointerId);
    this.roiDrag = { start: pt, cur: pt };
    this.drawOverlay();
  }

  onRoiPointerMove(ev) {
    if (!this.roiMode || !this.roiDrag) return;
    const pt = this.roiPoint(ev);
    if (!pt) return;
    this.roiDrag.cur = pt;
    this.drawOverlay();
  }

  onRoiPointerUp(ev) {
    if (!this.roiMode || !this.roiDrag) return;
    const start = this.roiDrag.start;
    const end = this.roiPoint(ev) || this.roiDrag.cur;
    this.roiDrag = null;
    const roi = [
      Math.min(start[0], end[0]), Math.min(start[1], end[1]),
      Math.max(start[0], end[0]), Math.max(start[1], end[1]),
    ];
    // 框太小（误拖）不保存，否则岗位区域变成一条细缝，会一直误报离岗
    if (roi[2] - roi[0] < 0.12 || roi[3] - roi[1] < 0.12) {
      this.roiBtn.textContent = '框太小，请重新拖拽';
      setTimeout(() => {
        this.roiBtn.textContent = '框选岗位';
      }, 1800);
      this.drawOverlay();
      return;
    }
    this.saveRoi(roi);
  }

  async saveRoi(roi) {
    this.roi = roi;
    this.drawOverlay();
    try {
      const res = await fetch(`/api/cameras/${encodeURIComponent(this.camera.id)}/roi`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ roi }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (Array.isArray(data.roi)) this.roi = data.roi;
      this.roiMode = false;
      this.roiDrag = null;
      this.tile.classList.remove('roi-mode');
      this.roiBtn.classList.remove('active');
      this.roiBtn.textContent = '框选岗位';
    } catch (err) {
      this.roiBtn.textContent = '保存失败，重试';
      setTimeout(() => {
        if (!this.roiMode) this.roiBtn.textContent = '框选岗位';
      }, 2500);
    }
    this.drawOverlay();
  }

  // 检测框 / 骨架 / 岗位区域叠加层，尺寸与视频 canvas 一致
  drawOverlay() {
    if (overlayStyle === 'original') return this.drawOriginalOverlay();
    window.MonitorOverlay.draw({
      canvas: this.overlay, ctx: this.octx, detection: this.detect,
      mode: detectionBoxesVisible ? overlayStyle : 'off',
      showKeypoints: keypointsVisible,
      roi: this.roi, roiMode: this.roiMode, roiDrag: this.roiDrag,
      displayBox: (person, now) => this.displayBox(person, now), now: performance.now(),
    });
  }

  drawOriginalOverlay() {
    const W = this.overlay.width;
    const H = this.overlay.height;
    if (!W || !H) return;
    const octx = this.octx;
    octx.clearRect(0, 0, W, H);
    if (!detectionBoxesVisible && !this.roiMode) return;
    const roiRect = (r) => [r[0] * W, r[1] * H, (r[2] - r[0]) * W, (r[3] - r[1]) * H];

    // 有自动座位时，用座位框表示岗位，不再画整幅 ROI 虚线，避免满屏都是框
    const hasSeats = !!(this.detect && (this.detect.workstations_configured || this.detect.seats?.length));
    if (!hasSeats || this.roiMode) {
    // 岗位区域：平时淡显，框选模式下高亮；拖动时显示实时框
    octx.save();
    octx.setLineDash([6, 6]);
    octx.lineWidth = this.roiMode ? 2 : 1.5;
    octx.strokeStyle = this.roiMode ? 'rgba(56, 189, 248, 0.95)' : 'rgba(56, 189, 248, 0.5)';
    octx.strokeRect(...roiRect(this.roi));
    octx.restore();
    if (this.roiMode && this.roiDrag) {
      const s = this.roiDrag.start;
      const c = this.roiDrag.cur;
      const preview = [
        Math.min(s[0], c[0]), Math.min(s[1], c[1]),
        Math.max(s[0], c[0]), Math.max(s[1], c[1]),
      ];
      octx.save();
      octx.setLineDash([]);
      octx.lineWidth = 2;
      octx.strokeStyle = '#38bdf8';
      octx.fillStyle = 'rgba(56, 189, 248, 0.16)';
      octx.fillRect(...roiRect(preview));
      octx.strokeRect(...roiRect(preview));
      octx.restore();
    }
    }

    // 开关只隐藏画面叠加层，后台检测、告警和岗位区域框选继续工作。
    if (!detectionBoxesVisible) return;

    const d = this.detect;
    if (!d || d.enabled === false) return;

    const sx = W / (d.width || W);
    const sy = H / (d.height || H);

    const main = d.person;
    const list = Array.isArray(d.persons) && d.persons.length
      ? d.persons
      : (main ? [main] : []);

    const BOX_BLUE = '#315bea';
    const RED = '#ef4444';
    const state = d.state || 'present';

    // 岗位人员用状态色加粗；画面里其他人都画出来，避免「只看到一个人」
    const same = (p) => main && p.box && main.box
      && p.box.every((v, i) => Math.abs(v - main.box[i]) < 0.5);

    const drawLabel = (text, x, y, color) => {
      octx.font = '600 12px system-ui, -apple-system, sans-serif';
      const tw = octx.measureText(text).width;
      const top = y < 20 ? y : y - 18;
      octx.fillStyle = color;
      octx.fillRect(x, top, tw + 10, 18);
      octx.fillStyle = '#fff';
      octx.fillText(text, x + 5, top + 13);
    };

    // 自动识别的座位(岗位)：空座灰色、在岗绿色、睡岗/离岗红色
    const SEAT_IDLE = 'rgba(148, 163, 184, 0.9)';
    for (const s of (d.seats || [])) {
      if (!Array.isArray(s.box) || s.box.length !== 4) continue;
      const r = [
        s.box[0] * W, s.box[1] * H,
        (s.box[2] - s.box[0]) * W, (s.box[3] - s.box[1]) * H,
      ];
      const alarm = s.active && (s.state === 'sleeping' || s.state === 'absent');
      const color = alarm ? RED : (s.occupied ? BOX_BLUE : SEAT_IDLE);
      octx.save();
      octx.globalAlpha = s.active ? 1 : 0.35;
      octx.setLineDash([5, 4]);
      octx.lineWidth = alarm ? 2 : 1.2;
      octx.strokeStyle = color;
      octx.strokeRect(...r);
      octx.restore();
    }

    // 关节点：只画置信度够的点，低分点直接跳过，避免在远景人物上画出一团噪点
    const drawSkeleton = (p, box, color, strong) => {
      if (!keypointsVisible) return;
      const kp = p.kp;
      if (!Array.isArray(kp) || !kp.length) return;
      const ox = (box[0] - p.box[0]) * sx;
      const oy = (box[1] - p.box[1]) * sy;
      const pts = kp.map((q) => {
        if (!Array.isArray(q) || q.length < 2) return null;
        const c = q.length > 2 ? q[2] : 1;
        return { x: q[0] * sx + ox, y: q[1] * sy + oy, ok: c >= 0.25 };
      });
      octx.save();
      octx.lineCap = 'round';
      octx.lineJoin = 'round';
      octx.lineWidth = strong ? 2.4 : 1.8;
      octx.globalAlpha = strong ? 0.98 : 0.82;
      for (let edgeIndex = 0; edgeIndex < SKELETON.length; edgeIndex += 1) {
        const [a, b] = SKELETON[edgeIndex];
        const pa = pts[a];
        const pb = pts[b];
        if (!pa || !pb || !pa.ok || !pb.ok) continue;
        octx.strokeStyle = POSE_EDGE_COLORS[edgeIndex] || color;
        octx.beginPath();
        octx.moveTo(pa.x, pa.y);
        octx.lineTo(pb.x, pb.y);
        octx.stroke();
      }
      octx.globalAlpha = strong ? 1 : 0.7;
      for (let pointIndex = 0; pointIndex < pts.length; pointIndex += 1) {
        const pt = pts[pointIndex];
        if (!pt || !pt.ok) continue;
        octx.beginPath();
        octx.fillStyle = POSE_POINT_COLORS[pointIndex] || color;
        octx.arc(pt.x, pt.y, strong ? 3.1 : 2.5, 0, Math.PI * 2);
        octx.fill();
        octx.lineWidth = 1;
        octx.strokeStyle = 'rgba(2, 6, 23, 0.8)';
        octx.stroke();
      }
      octx.restore();
    };

    const drawPerson = (p, stroke, isMain, text, box, showLabel) => {
      const b = box || p.box;
      const x = b[0] * sx;
      const y = b[1] * sy;
      const w = (b[2] - b[0]) * sx;
      const h = (b[3] - b[1]) * sy;
      drawSkeleton(p, b, stroke, isMain || showLabel);
      octx.lineWidth = isMain ? 2.2 : 1.8;
      octx.strokeStyle = stroke;
      octx.strokeRect(x, y, w, h);
      const identity = p.global_id ? String(p.global_id).replace(/^P-0*(?=\d)/,'P') : p.track != null ? `#${p.track}` : '人';
      const confidence = Number.isFinite(Number(p.score)) ? ` ${Math.round(Number(p.score)*100)}%` : '';
      const caption = `${identity}${confidence}${text === '睡岗' ? ' 睡岗' : ''}`;
      drawLabel(caption, x, y, stroke);
    };

    const now = performance.now();
    for (const p of list) {
      const isMain = same(p);
      // 后端对区域内每个人单独标记 sleeping，睡岗的人逐个变红
      const pSleep = p.sleeping === true && p.in_roi !== false;
      const box = this.displayBox(p, now);
      if (pSleep) {
        drawPerson(p, RED, isMain, '睡岗', box, true);
      } else {
        drawPerson(p, p.global_id && window.reidColor ? window.reidColor(p.global_id) : BOX_BLUE, isMain, '在岗', box, true);
      }
    }

    // 离岗时没有人体框可标，直接把岗位区域标红（仅在没识别到电脑工位时使用）
    if (state === 'absent' && !hasSeats) {
      const r = roiRect(this.roi);
      octx.save();
      octx.setLineDash([]);
      octx.lineWidth = 2.5;
      octx.strokeStyle = RED;
      octx.strokeRect(...r);
      octx.restore();
    }
  }

  /* ---------- 轨迹插值 + 前向预测：让框跟上画面 ---------- */
  syncTracks(list, now) {
    const keep = new Set();
    // 这帧检测结果本身有多旧（推理+排队），做补偿时先补掉这一段
    const ageMs = Math.min(Math.max(Number(this.detect && this.detect.age_ms) || 0, 0), 700);
    // 后端给这帧检测用的画面时刻(ms)，和显示帧的服务端时刻同源，差值是真正的“画面新旧差”
    const srcTs = Number(this.detect && this.detect.src_ts) || 0;
    for (const p of list) {
      if (p.track === undefined || p.track === null) continue;
      keep.add(p.track);
      const target = Array.isArray(p.box_smooth) && p.box_smooth.length === 4
        ? p.box_smooth
        : p.box;
      const prev = this.tracks.get(p.track);
      const from = prev ? this.trackBox(prev, now) : target;
      const v = this.trackVelocity(prev, target, now);
      // 插值时长跟着实际检测间隔走，原来固定 280ms 会剩下大半秒框是冻结的
      const dur = prev
        ? Math.min(Math.max(now - prev.t0, TRACK_MIN_MS), TRACK_MAX_MS)
        : 0;
      this.tracks.set(p.track, { from, to: target, v, ageMs, srcTs, t0: now, dur });
    }
    for (const tid of [...this.tracks.keys()]) {
      if (!keep.has(tid)) this.tracks.delete(tid);
    }
  }

  // 用两次检测的位置差估算速度(像素/秒)，EMA 抑制单帧噪声
  trackVelocity(prev, target, now) {
    if (!prev || !prev.to) return [0, 0, 0, 0];
    const dt = Math.max((now - prev.t0) / 1000, 0.08);
    const old = prev.v || [0, 0, 0, 0];
    const v = [];
    for (let i = 0; i < 4; i += 1) {
      const raw = (target[i] - prev.to[i]) / dt;
      v.push(old[i] * 0.35 + raw * 0.65);
    }
    // 每秒位移不到框宽/高的 5% 就当静止，不预测，避免静止时框来回抽
    const bw = Math.abs(target[2] - target[0]) || 1;
    const bh = Math.abs(target[3] - target[1]) || 1;
    const speed = Math.hypot((v[0] + v[2]) / 2, (v[1] + v[3]) / 2);
    if (speed < 0.05 * Math.max(bw, bh)) return [0, 0, 0, 0];
    return v;
  }

  // 预测位置 = 实测位置 + 速度 × (显示帧比检测帧新出来的时间 + 推理延迟)
  // 显示帧一直在往前走，框就跟着画面里的人一起走，不再落后
  predictBox(tr, now) {
    const v = tr.v;
    if (!v || (!v[0] && !v[1] && !v[2] && !v[3])) return tr.to;
    let skewMs = 0;
    if (this.frameT && tr.srcTs) {
      skewMs = this.frameT - tr.srcTs;
      // 两路时间戳对不上（重连/换流）就先不做外推，等下一帧再对齐
      if (skewMs < 0 || skewMs > 800) skewMs = 0;
    }
    const horizon = Math.min((skewMs + (tr.ageMs || 0)) / 1000, PREDICT_MS / 1000);
    // 长时间没有新检测就收回外推，避免框越飘越远
    const idle = now - tr.t0;
    const fade = idle <= 350 ? 1 : Math.max(0, 1 - (idle - 350) / 300);
    return [
      tr.to[0] + v[0] * horizon * fade,
      tr.to[1] + v[1] * horizon * fade,
      tr.to[2] + v[2] * horizon * fade,
      tr.to[3] + v[3] * horizon * fade,
    ];
  }

  trackBox(tr, now) {
    if (!tr || !tr.from) return null;
    const t = tr.dur > 0 ? Math.min(1, Math.max(0, (now - tr.t0) / tr.dur)) : 1;
    const k = 1 - Math.pow(1 - t, 3); // ease-out，起步快、收尾稳
    const to = this.predictBox(tr, now);
    return [
      tr.from[0] + (to[0] - tr.from[0]) * k,
      tr.from[1] + (to[1] - tr.from[1]) * k,
      tr.from[2] + (to[2] - tr.from[2]) * k,
      tr.from[3] + (to[3] - tr.from[3]) * k,
    ];
  }

  displayBox(p, now) {
    if (p.track === undefined || p.track === null) return p.box;
    const tr = this.tracks.get(p.track);
    if (!tr) return p.box_smooth || p.box;
    return this.trackBox(tr, now) || p.box;
  }

  requestOverlayFrame() {
    if (this.overlayRaf) return;
    const step = () => {
      this.overlayRaf = 0;
      this.drawOverlay();
      const now = performance.now();
      let moving = false;
      for (const tr of this.tracks.values()) {
        if (tr.t0 + tr.dur > now) {
          moving = true;
          break;
        }
      }
      if (moving) this.overlayRaf = requestAnimationFrame(step);
    };
    this.overlayRaf = requestAnimationFrame(step);
  }

  syncOverlay() {
    if (
      this.overlay.width !== this.canvas.width ||
      this.overlay.height !== this.canvas.height
    ) {
      this.overlay.width = this.canvas.width;
      this.overlay.height = this.canvas.height;
      this.drawOverlay();
    }
  }

  onFrame(buf) {
    this.latest = { buf, serverTime: this.latT };
    this.latT = 0;
    this.markFrame();
    this.pump();
  }

  // 解码永远只处理“最新一帧”，旧帧直接丢弃，避免画面越放越慢
  pump() {
    if (this.decoding || !this.latest || this.paused) return;
    this.decoding = true;
    const { buf, serverTime } = this.latest;
    this.latest = null;
    createImageBitmap(new Blob([buf], { type: 'image/jpeg' }))
      .then((bmp) => {
        if (this.closed || this.paused || this.backendSuspended) { bmp.close(); return; }
        if (this.canvas.width !== bmp.width || this.canvas.height !== bmp.height) {
          this.canvas.width = bmp.width;
          this.canvas.height = bmp.height;
          this.syncOverlay();
        }
        this.ctx.drawImage(bmp, 0, 0, this.canvas.width, this.canvas.height);
        bmp.close();
        if (serverTime) {
          this.frameT = serverTime;
          const lat = Date.now() - serverTime;
          if (lat >= 0 && lat < 3000) {
            this.pipelineLat = this.pipelineLat
              ? Math.round(this.pipelineLat * 0.7 + lat * 0.3)
              : Math.round(lat);
          }
        }
      })
      .catch(() => {
        /* 坏帧忽略 */
      })
      .finally(() => {
        this.decoding = false;
        if (this.latest) this.pump();
      });
  }

  tick() {
    if (this.backendSuspended) { this.fpsEl.textContent = '0 fps · 后端离线'; return; }
    const now = performance.now();
    this.frameTimes = this.frameTimes.filter((t) => now - t <= 1000);
    const fpsText = `${this.frameTimes.length} fps`;
    const latText = this.pipelineLat ? ` · ${this.pipelineLat}ms` : '';
    this.fpsEl.textContent = this.mode === 'live'
      ? `${fpsText}${latText}`
      : `${fpsText}${latText} · ${this.sourceMode === 'snapshot' ? '抓拍' : this.camera.livePassthrough === false ? '实时' : '回退'}`;

    if (this.lastFrameAt && now - this.lastFrameAt > 3000 && this.wasOnline) {
      this.wasOnline = false;
      this.setStatus('stalled');
    }

    // 检测消息超过 650ms 没更新就清掉旧框，避免“人走了框还在原地”。
    if (this.detect && this.detect.enabled !== false && now - this.detectAt > 650) {
      this.detect = null;
      this.tracks.clear();
      if (this.overlayRaf) {
        cancelAnimationFrame(this.overlayRaf);
        this.overlayRaf = 0;
      }
      this.drawOverlay();
      this.setDuty('unknown', '等待检测');
    }

    // 调试信息：排查画面/解码问题用（浏览器控制台 window.__cams）
    const info = {
      mode: this.mode,
      decoded: this.liveDecoded,
      errors: this.liveErrors,
      queue: this.decoder ? this.decoder.decodeQueueSize : -1,
      w: this.canvas.width,
      h: this.canvas.height,
      latency: this.pipelineLat,
      state: this.tile.dataset.state,
    };
    if (DEBUG_VIDEO_STATS) {
      try {
        if (this.canvas.width && this.canvas.height) {
          const p = this.ctx.getImageData(Math.floor(this.canvas.width / 2), Math.floor(this.canvas.height / 2), 1, 1).data;
          info.center = [p[0], p[1], p[2]];
        }
      } catch (_) {
        /* 跨域或 tainted canvas 时忽略 */
      }
    }
    window.__cams = window.__cams || {};
    window.__cams[this.camera.id] = info;
  }

  setStatus(state, error) {
    this.tile.dataset.state = state;
    this.pill.dataset.state = state;
    this.pill.textContent = STATUS_TEXT[state] || state;

    const show = state !== 'online';
    this.splash.classList.toggle('show', show);
    if (state === 'connecting') this.splashText.textContent = '正在连接视频流…';
    if (state === 'offline') this.splashText.textContent = '连接中断，正在重连…';
    if (state === 'stalled') this.splashText.textContent = '无画面信号，等待恢复…';
    if (state === 'error') this.splashText.textContent = error ? `拉流失败：${error}` : '视频流异常';

    // 掉线/拉流失败时清掉上一帧留下的检测框和状态，避免残留「离岗」「人员」标记
    if (state !== 'online' && this.octx) {
      this.detect = null;
      this.tracks.clear();
      if (this.overlayRaf) {
        cancelAnimationFrame(this.overlayRaf);
        this.overlayRaf = 0;
      }
      this.octx.clearRect(0, 0, this.overlay.width, this.overlay.height);
      this.setDuty('unknown', state === 'error' ? '检测不可用' : '等待画面');
    }
  }

  scheduleRetry() {
    clearTimeout(this.retryTimer);
    const delay = this.retryDelay;
    this.retryDelay = Math.min(this.retryDelay * 2, 8000);
    this.retryTimer = setTimeout(() => this.start(), delay);
  }

  pause() {
    this.paused = true;
    clearTimeout(this.retryTimer);
    clearTimeout(this.liveTimer);
    this.stopLiveProbe();
    this.closeWs();
    this.closeDecoder();
  }

  resume() {
    if (this.closed || !this.paused || this.backendSuspended) return;
    this.paused = false;
    this.start();
  }

  suspendBackend() {
    this.backendSuspended = true;
    this.pause();
    this.latest = null;
    this.pendingDetect = null;
    this.wasOnline = false;
    this.lastFrameAt = 0;
    this.frameTimes = [];
    this.pipelineLat = 0;
    this.setStatus('offline');
    this.ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    this.fpsEl.textContent = '0 fps · 后端离线';
    this.splashText.textContent = '后端已断开，等待重新启动';
    this.setDuty('unknown', '检测已暂停');
  }

  resumeBackend() {
    if (!this.backendSuspended) return;
    this.backendSuspended = false;
    if (!document.hidden) this.resume();
  }

  closeWs() {
    const ws = this.ws;
    this.ws = null;
    if (!ws) return;
    ws.onclose = null;
    ws.onerror = null;
    ws.onmessage = null;
    try {
      ws.close();
    } catch (_) {
      /* noop */
    }
  }

  toggleFullscreen() {
    if (document.fullscreenElement === this.tile) {
      document.exitFullscreen();
      return;
    }
    this.tile.requestFullscreen?.().catch(() => {
      /* 浏览器不允许时忽略 */
    });
  }

  destroy() {
    this.closed = true;
    clearInterval(this.fpsTimer);
    if (this.overlayRaf) cancelAnimationFrame(this.overlayRaf);
    clearTimeout(this.retryTimer);
    clearTimeout(this.liveTimer);
    this.stopLiveProbe();
    this.closeWs();
    this.closeDecoder();
    this.tile.remove();
  }
}

/* ---------------- 网格与布局 ---------------- */
function applyLayout(mode) {
  layout = mode;
  const count = players.size;
  let cols;
  if (mode === '1') cols = 1;
  else if (mode === '2') cols = Math.min(2, Math.max(1, count));
  else cols = count <= 1 ? 1 : count <= 4 ? 2 : 3;
  gridEl.style.setProperty('--cols', cols);
  gridEl.dataset.layout = mode;

  document.querySelectorAll('#layout-switch button').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.layout === mode);
    btn.setAttribute('aria-pressed', String(btn.dataset.layout === mode));
  });
}

function buildGrid(cameras) {
  players.forEach((p) => p.destroy());
  players.clear();
  gridEl.replaceChildren();

  for (const camera of cameras) {
    const player = new CameraPlayer(camera);
    players.set(camera.id, player);
    gridEl.appendChild(player.element);
  }
  applyLayout(layout);
  updateSummary();
}

function updateSummary() {
  const total = players.size;
  let online = 0;
  players.forEach((p) => {
    if (p.wasOnline) online += 1;
  });
  summaryEl.innerHTML = backendOnline === false ? `后端离线 · 在线 <strong>0</strong> / ${total}` : `在线 <strong>${online}</strong> / ${total}`;
}

/* ---------------- 五路检测统一落地节拍 ----------------
   检测消息先存起来，等所有摄像头都在同一个 160ms 节拍上再一起应用，
   五块画面的框、标签、3D 场景里的小人就会同步变化，而不是各路各跳各的。 */
function applyDetectTick() {
  for (const p of players.values()) {
    if (!p.pendingDetect) continue;
    const d = p.pendingDetect;
    p.pendingDetect = null;
    p.onDetect(d);
  }
}

(function startDetectSync() {
  const phase = DETECT_SYNC_MS - (performance.now() % DETECT_SYNC_MS);
  setTimeout(() => {
    applyDetectTick();
    setInterval(applyDetectTick, DETECT_SYNC_MS);
  }, phase);
})();

/* ---------------- 拉取摄像头列表 ---------------- */
async function loadCameras() {
  try {
    const res = await fetch('/api/cameras', { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const cameras = data.cameras || [];
    buildGrid(cameras);
  } catch (err) {
    gridEl.innerHTML = `<div class="tile" style="aspect-ratio:auto;grid-column:1/-1;padding:32px;text-align:center">
      <p class="splash-text">无法获取摄像头列表：${escapeHtml(String(err.message || err))}</p>
      <p class="splash-text">请确认后端已启动（python3 backend/app.py）</p>
    </div>`;
  }
}

/* ---------------- 告警展示 ---------------- */
let audioCtx = null;
const localAlerts = [];

function playBeep() {
  if (document.hidden) return;
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    const base = audioCtx.currentTime;
    [880, 660].forEach((freq, i) => {
      const at = base + i * 0.28;
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = 'square';
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, at);
      gain.gain.exponentialRampToValueAtTime(0.12, at + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, at + 0.24);
      osc.connect(gain).connect(audioCtx.destination);
      osc.start(at);
      osc.stop(at + 0.3);
    });
  } catch (_) {
    /* 浏览器限制音频时静默 */
  }
}

function fmtTime(ts) {
  const d = ts ? new Date(ts <= 1e11 ? ts * 1000 : ts) : new Date();
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function renderAlerts() {
  alertToggleEl.textContent = `告警 ${localAlerts.length}`;
  alertToggleEl.dataset.level = localAlerts.length ? 'alarm' : '';
  alertListEl.replaceChildren(
    ...localAlerts.map((ev) => {
      const li = document.createElement('li');
      li.className = 'alert-item';
      const kind = document.createElement('span');
      kind.className = 'alert-item-kind';
      kind.dataset.kind = ev.kind;
      kind.textContent = ev.kind === 'leave' ? '离岗' : '睡岗';
      const body = document.createElement('div');
      body.className = 'alert-item-body';
      const p = document.createElement('p');
      p.textContent = ev.message || `${ev.camera_name || '摄像头'} 告警`;
      const time = document.createElement('time');
      time.textContent = ev.time || fmtTime(ev.ts);
      body.append(p, time);
      if (ev.snapshot) {
        const link = document.createElement('a');
        link.className = 'alert-link';
        link.href = ev.snapshot;
        link.target = '_blank';
        link.rel = 'noopener';
        link.textContent = '截图';
        body.append(link);
      }
      if (ev.video) {
        const link = document.createElement('a');
        link.className = 'alert-link';
        link.href = ev.video;
        link.target = '_blank';
        link.rel = 'noopener';
        link.textContent = '回放（前后 10 秒）';
        body.append(link);
      }
      if (ev.workflow) {
        const review = document.createElement('button');
        review.className = 'alert-toggle alert-review-button';
        review.type = 'button';
        review.textContent = REVIEW_STATUS[ev.workflow] || '查看复核';
        review.addEventListener('click', () => {
          openReviewId = ev.id;
          reviewForm.reset();
          reviewFeedback.textContent = '';
          showReview(ev);
          reviewDialog.showModal();
        });
        body.append(review);
      }
      li.append(kind, body);
      return li;
    })
  );
}

function emitAlert(ev) {
  ev.time = ev.time || fmtTime();
  localAlerts.unshift(ev);
  if (localAlerts.length > 50) localAlerts.pop();
  renderAlerts();
  alertTextEl.textContent = `${ev.message} · ${ev.time}`;
  alertBarEl.hidden = false;
  playBeep();
}

async function loadAlerts() {
  try {
    const res = await fetch('/api/alerts?limit=50', { cache: 'no-store' });
    if (!res.ok) return;
    const data = await res.json();
    const list = data.alerts || [];
    reviewEnabled = Boolean(data.review_enabled);
    localAlerts.length = 0;
    for (const ev of list) localAlerts.push(ev);
    renderAlerts();
    const opened = list.find((ev) => ev.id === openReviewId);
    if (opened && reviewDialog.open) showReview(opened);
  } catch (_) {
    /* 后端未就绪时忽略 */
  }
}

function showReview(ev) {
  const evidence = document.getElementById('alertReviewEvidence');
  const media = window.EvidenceMedia.create(ev, evidence.querySelector('.review-media'));
  evidence.replaceChildren();
  evidence.append(media);
  const addLine = (message) => {
    const line = document.createElement('p');
    line.textContent = message;
    evidence.append(line);
  };
  addLine(ev.message);
  if (ev.incident) {
    const incident = ev.incident;
    const names = {active:'持续中', recovering:'恢复确认中', recovered:'已恢复', interrupted:'监测中断'};
    addLine(`事件状态：${names[incident.state] || incident.state} · 已观测异常 ${Math.round(incident.duration_seconds || 0)} 秒 · 触发记录合并 ${incident.occurrences || 1} 次`);
    if (incident.ended_at) addLine(`结束时间：${new Date(incident.ended_at * 1000).toLocaleString('zh-CN')}；${incident.state === 'interrupted' ? '监测中断不代表岗位恢复。' : '已由连续有效检测确认恢复。'}`);
  }
  if (ev.configuration_revision) addLine(`检测配置版本：${ev.configuration_revision}`);
  addLine(REVIEW_STATUS[ev.workflow] || '等待处理');
  for (const [url, label] of [[ev.snapshot, '查看截图'], [ev.video, '查看录像']]) {
    if (!url) continue;
    const link = document.createElement('a');
    link.className = 'alert-link';
    link.href = url;
    link.target = '_blank';
    link.rel = 'noopener';
    link.textContent = label;
    evidence.append(link);
  }
  if (ev.analysis) {
    const { summary, missing_evidence: missing, advice, advice_source: source, device, detection } = ev.analysis;
    addLine(summary);
    const llm = ev.analysis.llm;
    const visual = ev.analysis.vision;
    if (visual) {
      addLine(`视觉感知：${visual.successful_samples || 0}/${visual.sample_count || 0} 张画面可用（${visual.model || '未配置'}）`);
      for (const observation of visual.observations || []) {
        if (observation.status === 'success') addLine(`画面观察（${observation.source === 'event_snapshot' ? '告警截图' : '录像关键帧'}）：${observation.observation}`);
      }
      for (const tool of ev.analysis.tool_results || []) {
        addLine(`工具 ${tool.tool}：${tool.status === 'completed' ? '已执行' : '暂不可用'}；${tool.reason}`);
      }
    }
    if (llm?.status === 'success') {
      addLine(`${llm.model ? `本地模型（${llm.model}）` : '本地模型'}：${llm.summary}`);
      const assessments = { sufficient_for_review: '可供人工复核', incomplete: '证据不完整', conflicting: '证据存在矛盾' };
      addLine(`证据评估：${assessments[llm.evidence_assessment] || '等待核验'}`);
    } else if (llm?.status === 'unavailable') {
      addLine('本次模型调用失败，已使用规则提示。');
    }
    const threshold = detection?.threshold_seconds ?? ev.threshold_seconds;
    if (threshold != null) addLine(`告警时的检测阈值：${threshold} 秒`);
    if (missing?.length) addLine(`证据缺口：${missing.join('；')}`);
    if (device) {
      const observed = device.observed_at ? `（${fmtTime(device.observed_at)}）` : '';
      addLine(`设备现查${observed}：${DEVICE_FINDING[device.finding] || '状态未知'}`);
    }
    addLine(`${source === 'model' ? '模型建议' : '复核提示'}：${advice}`);
  }
  if (ev.review) addLine(`人工结论：${REVIEW_DECISION[ev.review.decision]}`);
  if (ev.handoffs?.training) {
    const training = ev.handoffs.training;
    if (training.status === 'unavailable') addLine('训练样本筛选暂不可用，可稍后通过接口查询。');
    else addLine(training.eligible ? '已筛选为待标注训练样本。' : '本事件未进入训练候选。');
  }
  reviewForm.hidden = ev.workflow !== 'waiting_review' || !reviewEnabled;
  if (ev.workflow === 'waiting_review' && !reviewEnabled) addLine('复核提交未配置。');
}

document.getElementById('alertReviewClose').addEventListener('click', () => reviewDialog.close());
window.addEventListener('agent-flow-review', async (event) => {
  try {
    await loadAlerts();
    const response = await fetch(`/api/agent/events/${encodeURIComponent(event.detail)}`, { cache: 'no-store' });
    if (!response.ok) throw new Error('unavailable');
    const data = await response.json();
    openReviewId = data.alert.id;
    reviewForm.reset();
    reviewFeedback.textContent = '';
    showReview(data.alert);
    if (!reviewDialog.open) reviewDialog.showModal();
  } catch (_) {
    document.getElementById('agentFlowConnection').textContent = '该事件暂时无法读取';
  }
});
reviewDialog.addEventListener('close', () => {
  openReviewId = null;
  reviewForm.reset();
});
reviewForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const eventId = openReviewId;
  const values = new FormData(reviewForm);
  const button = reviewForm.querySelector('button[type="submit"]');
  button.disabled = true;
  reviewFeedback.textContent = '';
  try {
    const response = await fetch(`/api/alerts/${encodeURIComponent(eventId)}/review`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${values.get('token')}`,
      },
      body: JSON.stringify({ decision: values.get('decision'), note: values.get('note'), reason: values.get('reason') || '' }),
    });
    if (!response.ok) {
      const message = response.status === 401 ? '复核密钥无效。'
        : response.status === 409 ? '告警已更新，请查看当前状态。' : '提交失败，请稍后重试。';
      if (openReviewId === eventId) reviewFeedback.textContent = message;
      if (response.status === 409) await loadAlerts();
      return;
    }
    if (openReviewId === eventId) {
      reviewFeedback.textContent = '结论已提交，等待 Agent 归档。';
      reviewForm.reset();
      reviewForm.hidden = true;
    }
    window.dispatchEvent(new CustomEvent('monitor-review-submitted',{detail:eventId}));
    await loadAlerts();
  } catch (_) {
    if (openReviewId === eventId) reviewFeedback.textContent = '连接失败，请稍后重试。';
  } finally {
    button.disabled = false;
  }
});

setInterval(() => {
  if (!alertPanelEl.hidden || reviewDialog.open) loadAlerts();
}, 4000);

/* ---------------- 工具函数 ---------------- */
function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (ch) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
  ));
}

function pad(n) {
  return String(n).padStart(2, '0');
}

// 切分 Annex-B 字节流。服务端现在按 access unit 发送，但保留对单 NAL
// 消息的兼容，便于旧的摄像头/服务端平滑切换。
function splitAnnexB(data) {
  const starts = [];
  for (let i = 0; i + 3 < data.length;) {
    if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 0 && data[i + 3] === 1) {
      starts.push(i);
      i += 4;
    } else if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 1) {
      starts.push(i);
      i += 3;
    } else {
      i += 1;
    }
  }
  if (!starts.length) return [];
  const out = [];
  for (let i = 0; i < starts.length; i += 1) {
    const end = i + 1 < starts.length ? starts[i + 1] : data.length;
    if (end > starts[i] + 3) out.push(data.subarray(starts[i], end));
  }
  return out;
}

// 按位读取 H.264 指数哥伦布 ue(v)，用于取 slice header 的 first_mb_in_slice
function readUE(bytes, bitPos) {
  let zeros = 0;
  const total = bytes.length * 8;
  while (bitPos < total) {
    const bit = (bytes[bitPos >> 3] >> (7 - (bitPos & 7))) & 1;
    if (bit) break;
    zeros += 1;
    bitPos += 1;
    if (zeros > 31) return null;
  }
  if (bitPos >= total) return null;
  bitPos += 1;
  let value = (1 << zeros) - 1;
  for (let i = 0; i < zeros; i += 1) {
    if (bitPos >= total) return null;
    const bit = (bytes[bitPos >> 3] >> (7 - (bitPos & 7))) & 1;
    value += bit << (zeros - 1 - i);
    bitPos += 1;
  }
  return value;
}

/* ---------------- 事件绑定 ---------------- */
if (keypointsToggleEl) {
  keypointsToggleEl.addEventListener('click', () => {
    keypointsVisible = !keypointsVisible;
    try { localStorage.setItem(KEYPOINTS_KEY, keypointsVisible ? '1' : '0'); } catch (_) {}
    updateDetectionToggle();
  });
}

if (detectionToggleEl) {
  detectionToggleEl.addEventListener('click', () => {
    setDetectionBoxesVisible(!detectionBoxesVisible);
  });
}

document.getElementById('layout-switch').addEventListener('click', (ev) => {
  const btn = ev.target.closest('button');
  if (btn) applyLayout(btn.dataset.layout);
});

document.getElementById('alertClose').addEventListener('click', () => {
  alertBarEl.hidden = true;
});

document.getElementById('alertPanelClose').addEventListener('click', () => {
  alertPanelEl.hidden = true;
});

alertToggleEl.addEventListener('click', () => {
  const opening = alertPanelEl.hidden;
  alertPanelEl.hidden = !opening;
  if (opening) {
    loadAlerts();
    collapseAlertsSoon(); // 展开就计时：不盯着看就自动收起
  } else {
    clearTimeout(alertPanelTimer);
  }
});

// 看的时候保持显示：鼠标在面板上不收起；移开一会儿或点画面其他位置就自动收起
let alertPanelTimer = 0;
const collapseAlertsSoon = () => {
  clearTimeout(alertPanelTimer);
  alertPanelTimer = setTimeout(() => {
    alertPanelEl.hidden = true;
  }, 5000);
};
alertPanelEl.addEventListener('mouseenter', () => clearTimeout(alertPanelTimer));
alertPanelEl.addEventListener('mouseleave', collapseAlertsSoon);
document.addEventListener('click', (ev) => {
  if (alertPanelEl.hidden) return;
  if (alertPanelEl.contains(ev.target) || alertToggleEl.contains(ev.target)) return;
  alertPanelEl.hidden = true;
});

// 浏览器要求用户交互后才允许播放提示音
document.addEventListener('click', () => {
  if (audioCtx && audioCtx.state === 'suspended') audioCtx.resume();
});

document.addEventListener('visibilitychange', () => {
  // 页面在后台时断开所有流，释放后端 CPU；回到前台自动重连
  players.forEach((p) => (document.hidden ? p.pause() : p.resume()));
});

setInterval(() => {
  const d = new Date();
  clockEl.textContent = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  updateSummary();
}, 1000);

loadCameras();
loadAlerts();

// Read-only presentation snapshot consumed by the command center.
window.monitorConsole = {
  snapshot: () => ({
    online: backendOnline, agent: backendOnline === true ? window.monitorAgentHealth : null,
    cameras: [...players.values()].map((p) => ({id:p.camera.id,name:p.camera.name,online:backendOnline === true && p.wasOnline,state:p.tile.dataset.state,detect:backendOnline === true && p.wasOnline && performance.now()-p.detectAt < 2000 ? p.detect : null})),
    alerts: localAlerts.slice(),
  }),
};

window.monitorWorkstationFrame = (cameraId) => {
  const player=players.get(cameraId);
  if (!player || backendOnline!==true || !player.wasOnline || !player.canvas.width) return null;
  try { return {url:player.canvas.toDataURL('image/jpeg',.8),width:player.canvas.width,height:player.canvas.height,capturedAt:Date.now()}; }
  catch (_) { return null; }
};
