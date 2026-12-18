"""单路摄像头：FFmpeg 拉 RTSP -> MJPEG 帧 -> 分发给 WebSocket 订阅者。

设计要点（低延迟 / 不卡顿）：
1. FFmpeg 侧极限压低缓冲：UDP 传输(失败自动回退 TCP)、max_delay=0、reorder_queue_size=0、
   单线程解码（避免帧线程预取多帧）、wallclock 时间戳（避免时间戳落后导致的累积延迟）、
   小 probesize；
2. 每个客户端队列只留最新帧，队列满就丢最旧画面，永远不积压；
3. 无人观看时自动停止 FFmpeg（idle_timeout），节省 CPU；
4. FFmpeg 异常退出 / 断流会指数退避自动重启；
5. 每帧顺带交给睡岗/离岗检测器（限频抽帧，不阻塞分发）。
"""
import asyncio
from collections import deque
import hashlib
import http.client
import logging
import os
import re
import secrets
import time
import urllib.parse

from config import CameraConfig

log = logging.getLogger("camera")

FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")
SOI = b"\xff\xd8"
EOI = b"\xff\xd9"
STALL_TIMEOUT = 12.0  # 已出画面后，超过该秒数没有新数据即判定断流
STREAM_READ_SIZE = 65536  # StreamReader.read 返回已有数据，不会等待读满。
SNAPSHOT_RETRY_INTERVAL = 20.0


class MjpegSplitter:
    """把 FFmpeg 输出的连续 JPEG 字节流切成一帧一帧"""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._search_from = 2

    def feed(self, data: bytes) -> list[bytes]:
        self._buf.extend(data)
        frames: list[bytes] = []
        while True:
            start = self._buf.find(SOI)
            if start < 0:
                # JPEG 起始标记可能恰好跨越两次读取。
                self._buf[:] = b"\xff" if self._buf.endswith(b"\xff") else b""
                break
            if start:
                del self._buf[:start]
                self._search_from = 2
            end = self._buf.find(EOI, self._search_from)
            if end < 0:
                if len(self._buf) > 4_000_000:  # 防止异常数据撑爆内存
                    self._buf.clear()
                    self._search_from = 2
                else:
                    self._search_from = max(2, len(self._buf) - 1)
                break
            frames.append(bytes(self._buf[: end + 2]))
            del self._buf[: end + 2]
            self._search_from = 2
        return frames


class CameraStream:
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
        self._latest_frame: tuple[float, bytes] | None = None
        # 高清检测源第一次解码/缩放需要更长的预热时间，避免刚启动就被
        # 低清预览用的 6 秒看门狗误杀。
        self._start_timeout = 15.0 if cfg.width >= 1280 else 6.0
        self._restart_delay = 1.0
        # 连续失败次数：设备拒绝会话（5XX）时逐步拉长重试间隔，避免频繁 SETUP 加重设备负担
        self._fails = 0
        self._fps = 0.0
        self._fps_tick = time.time()
        self._fps_count = 0
        self._transport = cfg.transport
        self._transport_fallback = False
        self.ai = None  # CameraAI，由 app 注入
        # 抓拍模式（设备 RTSP SETUP 恒 5XX 时使用）：复用连接 + 缓存 digest nonce，压低取帧延迟
        self._snap_conn = None
        self._snap_challenge = ""
        self._snap_nc = 0
        self._snap_request = asyncio.Lock()
        # 先尝试实时 RTSP，只有 RTSP 失败后才切换到抓拍兜底。
        self._snapshot_fallback = False
        self._snapshot_request_ms = 0.0
        self._recent = deque()
        self._recent_bytes = 0

    # ---------- 对外接口 ----------

    def status(self) -> dict:
        status = {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "online": self.state == "online",
            "clients": len(self.clients),
            "fps": round(self._fps, 1),
            "error": self.error,
            "transport": self._transport,
            "mode": "snapshot"
            if self.cfg.snapshot_url
            and (self.cfg.snapshot_primary or self._snapshot_fallback)
            else "rtsp",
            "livePassthrough": bool(
                self.cfg.live_passthrough
                and not (
                    self.cfg.snapshot_url
                    and self.cfg.snapshot_primary
                )
            ),
            "detection": self.ai.status() if self.ai else {"enabled": False},
            "frame_age_ms": round(max(0, time.time() - self._last_frame_at) * 1000)
                if self._last_frame_at else None,
            "snapshot_request_ms": round(self._snapshot_request_ms),
        }
        return status

    def attach_ai(self, ai) -> None:
        self.ai = ai

    def broadcast_json(self, payload: dict) -> None:
        """向所有订阅者广播一条文本消息（检测结果 / 状态更新）"""
        text = _json(payload)
        for queue in list(self.clients):
            self._push(queue, text, evict=False)

    def subscribe(self) -> asyncio.Queue:
        # 每帧由「时间戳 + JPEG」组成一个原子对，最多保留两帧，永远追最新。
        queue: asyncio.Queue = asyncio.Queue(maxsize=4)
        self.clients.add(queue)
        # 新订阅者先拿到当前状态，否则已在线的流转播时页面会一直停在「连接中」
        self._push(
            queue,
            _json(
                {
                    "type": "status",
                    "state": self.state,
                    "error": self.error,
                    "fps": round(self._fps, 1),
                    "mode": "snapshot"
                    if self.cfg.snapshot_url
                    and (self.cfg.snapshot_primary or self._snapshot_fallback)
                    else "rtsp",
                }
            ),
            evict=False,
        )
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
        self._snapshot_fallback = False
        self._latest_frame = None
        self._recent.clear()
        self._recent_bytes = 0

    # ---------- 生命周期 ----------

    async def _idle_stop(self) -> None:
        try:
            await asyncio.sleep(self.cfg.idle_timeout)
            if not self.clients:
                log.info("[%s] 无观看者，停止拉流以节省 CPU", self.id)
                await self.aclose()
        finally:
            if self._idle_task is asyncio.current_task():
                self._idle_task = None

    async def _supervise(self) -> None:
        try:
            while self.clients and not self._closing:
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
                    if self.cfg.snapshot_url and not self.cfg.snapshot_primary:
                        self._snapshot_fallback = True
                        log.warning("[%s] RTSP 不可用，切换到抓拍兜底", self.id)
                    # UDP 不通（部分设备关闭 RTP/UDP 或防火墙拦截）时自动回退 TCP
                    if self._transport != "tcp" and not self._transport_fallback:
                        self._transport_fallback = True
                        self._transport = "tcp"
                        log.info("[%s] UDP 拉流失败，改为 TCP 重试", self.id)

                if not self.clients or self._closing:
                    break
                self._fails += 1
                delay = self._restart_delay if self._fails < 8 else 60.0
                log.info("[%s] %.1fs 后自动重试", self.id, delay)
                await asyncio.sleep(delay)
                self._restart_delay = min(self._restart_delay * 2, 8.0)
        finally:
            await self._kill()
            self._fps = 0.0
            self.state = "idle"
            self._task = None

    async def _run_once(self) -> None:
        if self.cfg.snapshot_url and (
            self.cfg.snapshot_primary or self._snapshot_fallback
        ):
            if self.cfg.snapshot_primary or self.cfg.live_passthrough:
                await self._run_snapshot()
            else:
                await self._snapshot_with_recovery()
            return
        await self._run_rtsp()

    async def _snapshot_with_recovery(self) -> None:
        snapshot = asyncio.create_task(self._run_snapshot())
        recovery = asyncio.create_task(self._retry_rtsp())
        try:
            done, _ = await asyncio.wait((snapshot, recovery), return_when=asyncio.FIRST_COMPLETED)
            if snapshot in done:
                await snapshot
            await recovery
        finally:
            for task in (snapshot, recovery):
                if not task.done():
                    task.cancel()
            await asyncio.gather(snapshot, recovery, return_exceptions=True)

    async def _retry_rtsp(self) -> None:
        while self.clients and not self._closing:
            await asyncio.sleep(SNAPSHOT_RETRY_INTERVAL)
            try:
                # A failed RTSP SETUP can take several seconds. Continue serving
                # snapshots throughout the probe instead of locking their producer.
                await self._run_rtsp(recovering=True)
            except Exception as exc:
                if not self._snapshot_fallback:
                    raise  # RTSP had recovered and has just failed again.
                log.info("[%s] RTSP 尚未恢复: %s", self.id, exc)

    async def _run_rtsp(self, recovering: bool = False) -> None:
        cmd = self._build_cmd()
        log.info("[%s] 启动拉流", self.id)
        self._started_at = time.time()
        rtsp_frame_at = 0.0
        self._last_stderr = ""
        if not recovering:
            self.state = "starting"
            self.error = ""
            self._last_frame_at = 0.0
            self._fps_count = 0
            self._fps_tick = time.time()
            self._publish_status()

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._proc = proc
        splitter = MjpegSplitter()
        stderr_task = asyncio.create_task(self._drain_stderr(proc))
        watchdog = asyncio.create_task(self._watch(
            proc, lambda: rtsp_frame_at, 3.0 if recovering else self._start_timeout
        ))

        try:
            while True:
                # read(n) 有数据即可返回；较大的上限减少高分辨率 JPEG 的读取次数。
                chunk = await proc.stdout.read(STREAM_READ_SIZE)
                if not chunk:
                    break
                for frame in splitter.feed(chunk):
                    rtsp_frame_at = time.time()
                    if recovering and self._snapshot_fallback:
                        self._snapshot_fallback = False
                        self.state = "starting"  # Publish the new source on the first real frame.
                        log.info("[%s] RTSP 已恢复，切回实时视频", self.id)
                    self._on_frame(frame)

            # stdout 已结束：等 stderr 读完最后一行错误信息，再抛给监督循环
            try:
                await asyncio.wait_for(stderr_task, timeout=2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2)
                except asyncio.TimeoutError:
                    pass
            raise RuntimeError(
                self._last_stderr or f"FFmpeg 退出（code={proc.returncode}）"
            )
        finally:
            stderr_task.cancel()
            watchdog.cancel()
            await self._kill()

    async def _watch(self, proc: asyncio.subprocess.Process, last_frame, startup_timeout: float) -> None:
        """看门狗：摄像头卡死时主动杀掉 FFmpeg，让监督循环重新拉流"""
        while True:
            await asyncio.sleep(2)
            now = time.time()
            frame_at = last_frame()
            if frame_at and now - frame_at > STALL_TIMEOUT:
                self._last_stderr = "画面停滞，正在重启拉流"
                log.warning("[%s] 画面停滞超过 %.0f 秒，重启拉流", self.id, STALL_TIMEOUT)
            elif not frame_at and now - self._started_at > startup_timeout:
                self._last_stderr = "拉流超时：摄像头无响应"
                log.warning("[%s] 拉流超时，重启拉流", self.id)
            else:
                continue
            proc.kill()
            return

    @staticmethod
    def _digest_header(
        method: str, uri: str, user: str, pwd: str, challenge: str, nc: int = 1
    ) -> str:
        """按 RFC 2617 现算 Digest 认证头；nonce 可复用，nc 递增，避免每次都吃一次 401"""
        params = {
            m.group(1).lower(): m.group(2)
            for m in re.finditer(r'(\w+)="([^"]*)"', challenge)
        }
        realm = params.get("realm", "")
        nonce = params.get("nonce", "")
        qop = params.get("qop", "")
        ha1 = hashlib.md5(f"{user}:{realm}:{pwd}".encode()).hexdigest()
        ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
        head = (
            f'Digest username="{user}", realm="{realm}", nonce="{nonce}", '
            f'uri="{uri}", algorithm=MD5'
        )
        if qop:
            nc_text = f"{nc:08x}"
            cnonce = secrets.token_hex(8)
            resp = hashlib.md5(
                f"{ha1}:{nonce}:{nc_text}:{cnonce}:auth:{ha2}".encode()
            ).hexdigest()
            return (
                f'{head}, qop=auth, nc={nc_text}, cnonce="{cnonce}", '
                f'response="{resp}"'
            )
        resp = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
        return f'{head}, response="{resp}"'

    def _drop_snap_conn(self) -> None:
        if self._snap_conn is not None:
            try:
                self._snap_conn.close()
            except Exception:
                pass
            self._snap_conn = None

    def _fetch_snapshot(self) -> bytes:
        """拉一张 ISAPI 抓拍图：复用连接 + 缓存 nonce 预认证，少一个往返、低延迟"""
        parts = urllib.parse.urlsplit(self.cfg.snapshot_url)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        url_parts = urllib.parse.urlsplit(self.cfg.url)
        user = urllib.parse.unquote(url_parts.username or "")
        pwd = urllib.parse.unquote(url_parts.password or "")

        if self._snap_conn is None:
            self._snap_conn = http.client.HTTPConnection(
                parts.hostname, parts.port or 80, timeout=self.cfg.snapshot_timeout
            )
        headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
        if self._snap_challenge:
            self._snap_nc += 1
            headers["Authorization"] = self._digest_header(
                "GET", path, user, pwd, self._snap_challenge, self._snap_nc
            )
        try:
            self._snap_conn.request("GET", path, headers=headers)
            resp = self._snap_conn.getresponse()
            body = resp.read()
            if resp.status == 401 and self._snap_challenge:
                # nonce 过期：换新挑战再来一次
                self._snap_challenge = resp.getheader("WWW-Authenticate") or ""
                self._snap_nc = 1
                auth = self._digest_header(
                    "GET", path, user, pwd, self._snap_challenge, 1
                )
                self._snap_conn.request("GET", path, headers={**headers, "Authorization": auth})
                resp = self._snap_conn.getresponse()
                body = resp.read()
            elif resp.status == 401:
                self._snap_challenge = resp.getheader("WWW-Authenticate") or ""
                self._snap_nc = 1
                auth = self._digest_header(
                    "GET", path, user, pwd, self._snap_challenge, 1
                )
                self._snap_conn.request("GET", path, headers={**headers, "Authorization": auth})
                resp = self._snap_conn.getresponse()
                body = resp.read()
        except Exception:
            # 连接被设备关掉（Connection: close / 超时）时丢掉，下一轮重建
            self._drop_snap_conn()
            raise
        if (resp.getheader("Connection") or "").lower() == "close":
            self._drop_snap_conn()
        if resp.status != 200:
            raise RuntimeError(f"抓拍 HTTP {resp.status}")
        if not body.startswith(SOI):
            raise RuntimeError(f"抓拍返回异常（{len(body)} 字节）")
        return body

    async def _run_snapshot(self) -> None:
        """抓拍模式：设备 RTSP 服务异常（SETUP 恒 5XX）时，用 HTTP 抓拍维持画面与检测"""
        log.info("[%s] 使用 ISAPI 抓拍模式（该路 RTSP 服务不可用）", self.id)
        self.state = "starting"
        self.error = ""
        self._last_frame_at = 0.0
        self._started_at = time.time()
        self._publish_status()
        interval = 0.0 if self.cfg.snapshot_fps <= 0 else 1.0 / self.cfg.snapshot_fps
        fails = 0
        while self.clients and not self._closing and (self.cfg.snapshot_primary or self._snapshot_fallback):
            started = time.time()
            try:
                async with self._snap_request:
                    if not (self.cfg.snapshot_primary or self._snapshot_fallback):
                        break  # The RTSP probe already delivered a live frame.
                    started = time.time()
                    frame = await asyncio.to_thread(self._fetch_snapshot)
                self._snapshot_request_ms = (time.time() - started) * 1000
                if not (self.cfg.snapshot_primary or self._snapshot_fallback):
                    break  # A live frame won the recovery race while HTTP was in flight.
                fails = 0
                # 用请求发起时刻做时间戳，页面显示的延迟才包含设备出图耗时
                self._on_frame(frame, stamp=started)
            except Exception as exc:
                if not (self.cfg.snapshot_primary or self._snapshot_fallback):
                    break
                fails += 1
                self.error = f"抓拍失败: {exc}"
                log.warning("[%s] %s", self.id, self.error)
                # 设备忙/超时的时候越催越慢：失败后退避，让它缓过来再继续
                if fails >= 15:
                    raise RuntimeError(self.error)
                await asyncio.sleep(min(0.25 * 2 ** min(fails - 1, 4), 3.0))
                continue
            if interval > 0:
                await asyncio.sleep(max(0.0, interval - (time.time() - started)))
            else:
                await asyncio.sleep(0.01)
        if not self._snapshot_fallback and not self.cfg.snapshot_primary:
            self._drop_snap_conn()
        elif self.clients and not self._closing:
            raise RuntimeError(self.error or "抓拍循环结束")

    def _build_cmd(self) -> list[str]:
        cfg = self.cfg
        # 不使用 fps 过滤器。部分摄像头的 RTSP 时间戳不连续，fps 过滤器会
        # 为补齐时间戳重复旧帧，造成画面追不上实时流。队列本身会丢弃旧帧。
        # MJPEG's encoder time base rounds wall-clock timestamps to the frame
        # period. Bursty RTSP arrivals can then produce duplicate PTS and abort
        # the encoder. Generate a monotonic timeline without a buffering fps filter.
        vf = f"scale={cfg.width}:-2,setpts=N/({max(1, cfg.fps)}*TB)"
        base = [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-filter_threads", "1", "-filter_complex_threads", "1"]

        if cfg.url.startswith("demo://"):
            # 本地无摄像头时可用 demo://testsrc=size=960x540:rate=15 模拟画面
            base += ["-re", "-f", "lavfi", "-i", cfg.url[len("demo://") :] or "testsrc"]
        else:
            # 低延迟关键参数：
            # -max_delay 0 / -reorder_queue_size 0：RTP 不等待重排序，包到即用
            # -threads 1：解码单线程，避免 frame threading 预取多帧造成固定延迟
            # -use_wallclock_as_timestamps 1：用到达时间当时间戳，避免源时间戳落后导致越积越多
            # -rtsp_transport udp：无 TCP 重传阻塞，局域网延迟最低（失败自动回退 TCP）
            base += [
                "-rtsp_transport", self._transport,
                "-allowed_media_types", "video",
                "-timeout", "5000000",  # 5 秒 socket 超时，摄像头不可达时快速失败
                "-max_delay", "0",
                "-reorder_queue_size", "0",
                "-fflags", "nobuffer+discardcorrupt",
                "-flags", "low_delay",
                "-probesize", "32768",
                "-analyzeduration", "0",
                "-use_wallclock_as_timestamps", "1",
                "-threads", "1",
                "-i", cfg.url,
            ]

        return base + [
            "-an",
            "-vf", vf,
            "-enc_time_base", "1:1000000",
            "-c:v", "mjpeg",
            "-threads", "1",
            "-q:v", str(cfg.quality),
            "-fps_mode", "passthrough",
            "-muxdelay", "0",
            "-muxpreload", "0",
            "-f", "mjpeg",
            "-",
        ]

    # ---------- 帧分发 ----------

    def _on_frame(self, frame: bytes, stamp: float | None = None) -> None:
        now = time.time()
        first = self.state != "online"
        self.state = "online"
        self.error = ""
        self._last_frame_at = now
        self._restart_delay = 1.0
        self._fails = 0

        self._fps_count += 1
        if now - self._fps_tick >= 1.0:
            self._fps = self._fps_count / (now - self._fps_tick)
            self._fps_tick, self._fps_count = now, 0

        if first:
            log.info("[%s] 画面已就绪（%.0f KB/帧）", self.id, len(frame) / 1024)
            self._publish_status()

        # 限频抽帧给睡岗/离岗检测（不阻塞画面分发）
        if self.ai is not None:
            self.ai.offer(frame)

        captured = stamp if stamp is not None else now
        self._latest_frame = (captured, frame)
        if self.cfg.snapshot_url and not self.cfg.live_passthrough:
            if not self._recent or captured - self._recent[-1][0] >= 0.12:
                self._recent.append((captured, frame))
                self._recent_bytes += len(frame)
                while self._recent and (captured - self._recent[0][0] > 26 or self._recent_bytes > 32_000_000):
                    self._recent_bytes -= len(self._recent.popleft()[1])

        for queue in list(self.clients):
            # 每帧带一个服务端时间戳，前端据此显示真实管线延迟
            self._push_pair(
                queue,
                _json({"type": "f", "t": round(captured * 1000)}),
                frame,
            )

    def clip_frames(self, start: float, end: float) -> list[tuple[float, bytes]]:
        return [(ts, frame) for ts, frame in self._recent if start <= ts <= end]

    def _push(self, queue: asyncio.Queue, item: bytes | str, evict: bool = True) -> None:
        # evict=True：画面帧，队列满丢最旧；evict=False：状态消息，满则丢弃自己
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
        """原子地放入时间戳和 JPEG，避免队列淘汰后时间戳与画面错配。"""
        while queue.qsize() > queue.maxsize - 2:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            queue.put_nowait(marker)
            queue.put_nowait(frame)
        except asyncio.QueueFull:
            pass

    def _publish_status(self) -> None:
        payload = {
            "type": "status",
            "state": self.state,
            "error": self.error,
            "fps": round(self._fps, 1),
            "transport": self._transport,
            "mode": "snapshot" if self.cfg.snapshot_url and (
                self.cfg.snapshot_primary or self._snapshot_fallback
            ) else "rtsp",
        }
        self.broadcast_json(payload)

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        tail = ""
        assert proc.stderr is not None
        while True:
            data = await proc.stderr.read(4096)
            if not data:
                break
            tail = (tail + data.decode("utf-8", "ignore"))[-800:]
        self._last_stderr = re.sub(r"(?:rtsp|https?)://[^\s]+", "<camera URL>", tail.strip())[-800:]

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
