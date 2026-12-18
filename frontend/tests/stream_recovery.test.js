'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
const playerSource = source.slice(
  source.indexOf('class CameraPlayer {'),
  source.indexOf('/* ---------------- 网格与布局')
);
const timers = new Map();
const sockets = [];
let nextTimer = 0;

class FakeWebSocket {
  constructor(url) {
    this.url = url;
    sockets.push(this);
  }

  close() {
    if (this.onclose) this.onclose();
  }
}

const context = {
  WebSocket: FakeWebSocket,
  window: { VideoDecoder: function VideoDecoder() {} },
  location: { protocol: 'http:', host: 'localhost' },
  setTimeout(fn, ms) {
    const id = ++nextTimer;
    timers.set(id, { fn, ms });
    return id;
  },
  clearTimeout(id) { timers.delete(id); },
  console,
  performance: { now: () => 0 },
  Map,
  Set,
  Date,
};
vm.createContext(context);
const CameraPlayer = vm.runInContext(`${playerSource}\nCameraPlayer;`, context);

function createPlayer() {
  const player = Object.create(CameraPlayer.prototype);
  Object.assign(player, {
    camera: { id: 'cam-05' },
    canRetryLive: true,
    closed: false,
    paused: false,
    useMjpeg: true,
    liveProbe: null,
    liveProbeTimer: null,
    liveRetryTimer: null,
    liveAttempts: 0,
  });
  player.closeWs = () => { player.closedMjpeg = true; };
  player.connectLive = () => { player.switchedToLive = true; };
  return player;
}

function fireRetry(player) {
  const timer = timers.get(player.liveRetryTimer);
  assert(timer);
  assert.strictEqual(timer.ms, 30000);
  timers.delete(player.liveRetryTimer);
  timer.fn();
  return sockets[sockets.length - 1];
}

const player = createPlayer();
player.onMeta({ camera: { mode: 'snapshot', livePassthrough: true } });
let socket = fireRetry(player);
socket.onmessage({ data: JSON.stringify({ type: 'status', state: 'error' }) });
assert(player.useMjpeg);
assert(player.liveRetryTimer);
assert(!player.closedMjpeg);

socket = fireRetry(player);
socket.onmessage({ data: JSON.stringify({ type: 'status', state: 'online' }) });
assert(!player.useMjpeg);
assert(player.closedMjpeg);
assert(player.switchedToLive);

const legacy = createPlayer();
legacy.useMjpeg = false;
legacy.onMeta({ camera: { mode: 'h264' }, accessUnits: true });
assert(legacy.canRetryLive);
assert(!legacy.useMjpeg);
assert(legacy.accessUnits);

const direct = createPlayer();
direct.useMjpeg = false;
direct.frameTimestamps = new Map();
direct.setStatus = () => {};
direct.handleText = () => {};
direct.fallbackToMjpeg = () => { direct.fallbackStarted = true; };
CameraPlayer.prototype.connectLive.call(direct);
socket = sockets[sockets.length - 1];
socket.onmessage({ data: JSON.stringify({ type: 'status', state: 'error' }) });
assert(direct.fallbackStarted, 'an RTSP error should start fallback immediately');

console.log('Stream recovery checks passed');

// A stopped backend must not keep old frames, tracks or queued decodes live.
const disconnected = Object.create(CameraPlayer.prototype);
let cleared = 0;
Object.assign(disconnected, {
  pause() { this.paused = true; },
  setStatus(state) { this.state = state; this.detect = null; },
  setDuty(state, text) { this.duty = text; },
  ctx: { clearRect() { cleared += 1; } },
  canvas: { width: 640, height: 360 },
  fpsEl: {}, splashText: {}, latest: { buf: 'old frame' },
  pendingDetect: { persons: [{}] }, wasOnline: true, lastFrameAt: 10,
  frameTimes: [1,2,3], pipelineLat: 100,
});
disconnected.suspendBackend();
assert(disconnected.backendSuspended && disconnected.paused);
assert.strictEqual(disconnected.latest, null);
assert.strictEqual(disconnected.pendingDetect, null);
assert.strictEqual(disconnected.wasOnline, false);
assert.strictEqual(disconnected.state, 'offline');
assert.strictEqual(disconnected.frameTimes.length, 0);
assert.strictEqual(cleared, 1);
let lateFrameClosed = false;
disconnected.drawVideoFrame({ close() { lateFrameClosed = true; } });
assert(lateFrameClosed, 'late decoder output must be discarded after disconnection');
disconnected.tick();
assert.strictEqual(disconnected.fpsEl.textContent, '0 fps · 后端离线');
let reconnects = 0;
disconnected.resume = () => { reconnects += 1; };
context.document = { hidden: false };
disconnected.resumeBackend();
assert.strictEqual(reconnects, 1);
assert.strictEqual(disconnected.backendSuspended, false);
console.log('Backend disconnection and recovery checks passed');
