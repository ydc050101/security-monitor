"""低延迟通道：FFmpeg H.264 直通（copy，不转码）-> WebSocket 按访问单元发送 -> 浏览器 WebCodecs 解码。

为什么延迟低：
1. 服务端不做解码/JPEG 重编码，省掉两个编码环节；
2. NAL 到达即聚合成完整访问单元发送，不按帧率节流；队列满时只淘汰完整旧帧；
3. 浏览器 WebCodecs 硬解后直接画到 canvas，没有 <video> 的内部缓冲。
"""
import asyncio
import collections
import logging
import os
import time

from config import CameraConfig

log = logging.getLogger("h264")

FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")
STALL_TIMEOUT = 12.0
START_TIMEOUT = 6.0
STREAM_READ_SIZE = 65536  # read(n) 不等待读满，较大上限可减少高码率流的读取次数。
# 留存告警前后各 10 秒，缓冲多留几秒容错
CLIP_MAX_SECONDS = 26.0
# 码率较高时仅按时间淘汰会让取证缓冲占用过多内存，双重上限更稳。
CLIP_MAX_BYTES = 64 * 1024 * 1024


class NalSplitter:
    """从连续 H.264 Annex-B 字节流里切出完整 NAL（含起始码）"""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        self._buf.extend(data)
        out: list[bytes] = []
        while True:
            s = self._buf.find(b"\x00\x00\x01")
            if s < 0:
                if len(self._buf) > 4_000_000:
                    self._buf.clear()
                break
            n = self._buf.find(b"\x00\x00\x01", s + 3)
            if n < 0:
                break  # 最后一个 NAL 还没收完整（可能被拆包）
            out.append(bytes(self._buf[s:n]))
            del self._buf[:n]
        return out


def nal_type(nal: bytes) -> int:
    if len(nal) >= 4 and nal[2] == 1:
        return nal[3] & 0x1F
    if len(nal) >= 5 and nal[3] == 1:
        return nal[4] & 0x1F
    return -1


def first_mb(nal: bytes) -> int | None:
    """读取 slice header 的 first_mb_in_slice；0 表示一帧的第一个 slice。

    只对 VCL NAL（1/5）有效，读取失败返回 None。
    """
    t = nal_type(nal)
    if t not in (1, 5):
        return None
    # 跳过 Annex-B 起始码和 1 字节 NAL header，再读取 slice header。
    start = 4 if nal[:4] == b"\x00\x00\x00\x01" else 3
    if len(nal) <= start + 1:
        return None
    bits: list[int] = []
    zeros = 0
    for byte in nal[start + 1 :]:
        if zeros >= 2 and byte == 0x03:  # 跳过防竞争字节
            zeros = 0
            continue
        zeros = zeros + 1 if byte == 0 else 0
        for k in range(7, -1, -1):
            bits.append((byte >> k) & 1)
            if len(bits) >= 32:
                break
        if len(bits) >= 32:
            break
    idx = 0
    z = 0
    while idx < len(bits) and bits[idx] == 0:
        z += 1
        idx += 1
    if idx >= len(bits) or z > 16:
        return None
    idx += 1
    # ue(v) = 2^leading_zero_bits - 1 + info_bits。
    val = (1 << z) - 1
    for _ in range(z):
        if idx >= len(bits):
            return None
        val += bits[idx] << (z - 1 - _)
        idx += 1
    return val


class H264Stream:
    def __init__(self, cfg: CameraConfig) -> None:
        self.cfg = cfg
        self.id = cfg.id
        self.name = cfg.name

        self.state = "idle"  # idle | starting | online | error
        self.error = ""

        self.clients: set[asyncio.Queue] = set()
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None
        self._idle_task: asyncio.Task | None = None
        self._closing = False

        self._last_stderr = ""
        self._started_at = 0.0
        self._last_frame_at = 0.0
        self._restart_delay = 1.0
        self._fails = 0
        self._transport = cfg.transport
        self._transport_fallback = False

        self._fps = 0.0
        self._fps_tick = time.time()
        self._fps_count = 0
        self._key_frames = 0
        # 摄像头通常只在流开头发一次 SPS/PPS，后接入的客户端会收不到，
        # 前端就无法 configure 解码器。这里缓存并补发给每个新订阅者。
        self._sps: bytes | None = None
        self._pps: bytes | None = None
        # 按完整访问单元（通常就是一帧）分发，避免队列满时只丢掉一帧里的
        # 某个 slice/NAL，导致 WebCodecs 解码器长期等不到可恢复的关键帧。
        self._au: list[bytes] = []
        self._au_ts = 0.0
        self.ai = None
        # 告警取证用：近期 VCL NAL 环形缓冲，按时间和总字节数双重淘汰
        self._recent: collections.deque = collections.deque()
        self._recent_bytes = 0
        self._keepalive = False

    def status(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "online": self.state == "online",
            "clients": len(self.clients),
            "fps": round(self._fps, 1),
            "error": self.error,
            "transport": self._transport,
            "mode": "h264",
            "livePassthrough": bool(
                self.cfg.live_passthrough
                and not (self.cfg.snapshot_url and self.cfg.snapshot_primary)
            ),
            "detection": self.ai.status() if self.ai else {"enabled": False},
        }

    def attach_ai(self, ai) -> None:
        self.ai = ai

    def broadcast_json(self, payload: dict) -> None:
        text = _json(payload)
        for queue in list(self.clients):
            self._push(queue, text, evict=False)

    def subscribe(self) -> asyncio.Queue:
        # 一个槽位容纳「帧时间戳 + 完整访问单元」，最多保留两帧，永远追最新。
        queue: asyncio.Queue = asyncio.Queue(maxsize=4)
        # 新客户端先补发 SPS/PPS，否则中途接入的解码器永远等不到参数集
        if self._sps:
            self._push(queue, self._sps, evict=False)
        if self._pps:
            self._push(queue, self._pps, evict=False)
        self.clients.add(queue)
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
            self._idle_task = None
        if self._task is None or self._task.done():
            self._closing = False
            self._task = asyncio.create_task(self._supervise())
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self.clients.discard(queue)
        if not self.clients and self._idle_task is None:
            self._idle_task = asyncio.create_task(self._idle_stop())

    async def aclose(self) -> None:
        self._closing = True
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
            self._idle_task = None
        task = self._task
        if task and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception:
                pass
        self._task = None
        await self._kill()
        self.state = "idle"
        self.error = ""
        self._fps = 0.0
        self._last_frame_at = 0.0

    async def _idle_stop(self) -> None:
        try:
            await asyncio.sleep(self.cfg.idle_timeout)
            # 为告警取证常驻时，即使没人看也不停流（环形缓冲需要连续数据）
            if not self.clients and not self._keepalive:
                log.info("[%s] 无观看者，停止低延迟拉流", self.id)
                await self.aclose()
        finally:
            if self._idle_task is asyncio.current_task():
                self._idle_task = None

    def start(self, keepalive: bool = False) -> None:
        """无人观看也保持拉流，用于持续缓存告警视频片段"""
        self._keepalive = keepalive
        if self._task is None or self._task.done():
            self._closing = False
            self._task = asyncio.create_task(self._supervise())

    async def _supervise(self) -> None:
        try:
            while (self.clients or self._keepalive) and not self._closing:
                try:
                    await self._run_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.error = str(exc).strip() or "未知错误"
                    self.state = "error"
                    self._fps = 0.0
                    self._publish_status()
                    log.warning("[%s] %s", self.id, self.error)
                    if self._transport != "tcp" and not self._transport_fallback:
                        self._transport_fallback = True
                        self._transport = "tcp"
                        log.info("[%s] UDP 拉流失败，改为 TCP 重试", self.id)

                if (not self.clients and not self._keepalive) or self._closing:
                    break
                log.info("[%s] %.1fs 后重试低延迟拉流", self.id, self._restart_delay)
                await asyncio.sleep(self._restart_delay)
                self._restart_delay = min(self._restart_delay * 2, 8.0)
                self._fails += 1
                if self._fails >= 8:
                    await asyncio.sleep(60.0)
        finally:
            await self._kill()
            self._fps = 0.0
            self.state = "idle"
            if self._task is asyncio.current_task():
                self._task = None

    async def _run_once(self) -> None:
        cmd = self._build_cmd()
        log.info("[%s] 启动低延迟直通", self.id)
        self.state = "starting"
        self.error = ""
        self._last_frame_at = 0.0
        self._started_at = time.time()
        self._fps_count = 0
        self._fps_tick = time.time()
        self._publish_status()

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._proc = proc
        splitter = NalSplitter()

        async def drain_stderr():
            tail = ""
            assert proc.stderr is not None
            while True:
                data = await proc.stderr.read(4096)
                if not data:
                    break
                tail = (tail + data.decode("utf-8", "ignore"))[-800:]
            self._last_stderr = tail.strip().splitlines()[-1] if tail.strip() else ""

        stderr_task = asyncio.create_task(drain_stderr())
        watchdog = asyncio.create_task(self._watch(proc))
        try:
            while True:
                # read(n) 有数据即可返回。流停滞时 watchdog 会关闭管道。
                chunk = await proc.stdout.read(STREAM_READ_SIZE)
                if not chunk:
                    break
                for nal in splitter.feed(chunk):
                    self._on_nal(nal)

            try:
                await asyncio.wait_for(stderr_task, timeout=2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2)
                except asyncio.TimeoutError:
                    pass
            raise RuntimeError(self._last_stderr or f"FFmpeg 退出（code={proc.returncode}）")
        finally:
            stderr_task.cancel()
            watchdog.cancel()
            self._flush_au()
            await self._kill()

    async def _watch(self, proc) -> None:
        while True:
            await asyncio.sleep(2)
            now = time.time()
            if self._last_frame_at and now - self._last_frame_at > STALL_TIMEOUT:
                self._last_stderr = "低延迟画面停滞，正在重启拉流"
                log.warning("[%s] 画面停滞超过 %.0f 秒，重启", self.id, STALL_TIMEOUT)
            elif not self._last_frame_at and now - self._started_at > START_TIMEOUT:
                self._last_stderr = "拉流超时：摄像头无响应"
                log.warning("[%s] 拉流超时，重启", self.id)
            else:
                continue
            proc.kill()
            return

    def _build_cmd(self) -> list[str]:
        cfg = self.cfg
        base = [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-nostdin"]
        if cfg.url.startswith("demo://"):
            base += [
                "-f", "lavfi", "-re", "-i", cfg.url[len("demo://") :] or "testsrc",
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-g", "25", "-pix_fmt", "yuv420p", "-f", "h264", "-",
            ]
            return base
        base += [
            "-rtsp_transport", self._transport,
            "-timeout", "5000000",
            "-max_delay", "0",
            "-reorder_queue_size", "0",
            "-fflags", "nobuffer+discardcorrupt",
            "-flags", "low_delay",
            "-avioflags", "direct",
            "-probesize", "32768",
            "-analyzeduration", "0",
            "-i", cfg.url,
            "-an",
        ]
        if cfg.transcode:
            # 设备子码流是 HEVC 等非 H.264 编码时，转成 H.264 再走低延迟通道；
            # ultrafast + zerolatency 保证延迟和直通差不多，CPU 占用也很低
            base += [
                "-vf", f"scale={cfg.width}:-2,fps={cfg.fps}",
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-tune", "zerolatency",
                "-g", str(max(10, cfg.fps * 2)),
                "-keyint_min", str(max(5, cfg.fps)),
                "-bf", "0",
                "-profile:v", "baseline",
                "-level", "4.1",
                "-pix_fmt", "yuv420p",
                "-threads", "2",
            ]
        else:
            base += ["-c:v", "copy"]
        base += [
            "-flush_packets", "1",
            "-muxdelay", "0",
            "-muxpreload", "0",
            "-f", "h264",
            "-",
        ]
        return base

    def _on_nal(self, nal: bytes) -> None:
        t = nal_type(nal)
        if t < 0:
            return
        if t == 7:
            self._sps = nal
            # 参数集变化要及时通知已经连接的浏览器；它们不属于视频帧，单独发送即可。
            for queue in list(self.clients):
                self._push(queue, nal)
            return
        elif t == 8:
            self._pps = nal
            for queue in list(self.clients):
                self._push(queue, nal)
            return
        now = time.time()
        self._remember(now, t, nal)
        if t in (1, 5) and first_mb(nal) == 0:
            # 新帧开始：先把上一帧作为一个整体发出去，队列只会丢完整帧。
            self._flush_au()
            self._au = [nal]
            self._au_ts = now
            self._mark_frame(now, t)
            return
        if t in (1, 5):
            # 同一帧的后续 slice
            self._au.append(nal)
            return
        # 其它 NAL（例如 SEI）跟在当前访问单元后，不单独占一个队列槽位。
        if self._au:
            self._au.append(nal)

    def _mark_frame(self, now: float, t: int) -> None:
        """更新状态并记住帧时间；实际网络发送在 _flush_au 中完成。"""
        self._last_frame_at = now
        self._restart_delay = 1.0
        self._fails = 0
        self._fps_count += 1
        if now - self._fps_tick >= 1.0:
            self._fps = self._fps_count / (now - self._fps_tick)
            self._fps_tick, self._fps_count = now, 0
        first = self.state != "online"
        self.state = "online"
        self.error = ""
        if t == 5:
            self._key_frames += 1
        if first:
            log.info("[%s] 低延迟画面已就绪", self.id)
            self._publish_status()

    def _flush_au(self) -> None:
        """按访问单元广播，防止客户端队列丢半帧。"""
        if not self._au:
            return
        data = b"".join(self._au)
        mark = _json({"type": "f", "t": round(self._au_ts * 1000)})
        for queue in list(self.clients):
            self._push_pair(queue, mark, data)
        self._au = []
        self._au_ts = 0.0

    def _remember(self, ts: float, t: int, nal: bytes) -> None:
        if t not in (1, 5, 7, 8):
            return
        self._recent.append((ts, nal))
        self._recent_bytes += len(nal)
        cutoff = ts - CLIP_MAX_SECONDS
        while self._recent and (
            self._recent[0][0] < cutoff or self._recent_bytes > CLIP_MAX_BYTES
        ):
            _, old = self._recent.popleft()
            self._recent_bytes -= len(old)

    def clip_bytes(self, start_ts: float, end_ts: float) -> bytes:
        """取出 [start_ts, end_ts] 的 Annex-B 片段，从关键帧起、补上 SPS/PPS。"""
        items = [(ts, nal) for ts, nal in self._recent if start_ts <= ts <= end_ts]
        idx = next((i for i, (_, nal) in enumerate(items) if nal_type(nal) == 5), None)
        if idx is None:
            return b""
        out = bytearray()
        if self._sps:
            out += self._sps
        if self._pps:
            out += self._pps
        for _, nal in items[idx:]:
            out += nal
        return bytes(out)

    def _push(self, queue: asyncio.Queue, item: bytes | str, evict: bool = True) -> None:
        # evict=True：视频数据，队列满时丢最旧的一帧，保证永远追最新
        # evict=False：控制/状态消息，队列满时丢弃自己，绝不挤掉视频 NAL
        if queue.full():
            if not evict:
                return
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def _push_pair(self, queue: asyncio.Queue, marker: str, frame: bytes) -> None:
        """原子地放入时间戳和完整访问单元，满队列时按帧淘汰旧数据。"""
        # marker + frame 需要两个槽位；保留控制消息时，最多只保留最近两帧。
        while queue.qsize() > queue.maxsize - 2:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            queue.put_nowait(marker)
            queue.put_nowait(frame)
        except asyncio.QueueFull:
            # 极端并发下不要阻塞事件循环，下一帧会继续追上来。
            pass

    def _publish_status(self) -> None:
        self.broadcast_json(
            {
                "type": "status",
                "state": self.state,
                "error": self.error,
                "fps": round(self._fps, 1),
                "transport": self._transport,
            }
        )

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.returncode is not None:
            return
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            proc.kill()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2)
            except asyncio.TimeoutError:
                log.warning("[%s] FFmpeg 进程未能退出（pid=%s）", self.id, proc.pid)


def _json(payload: dict) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False)
