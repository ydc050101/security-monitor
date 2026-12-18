"""多路实时安防监控 - 后端入口

启动：python3 app.py  或  uvicorn app:app --host 0.0.0.0 --port 8000
"""
import asyncio
import hmac
import json
import logging
import os
import re
import time
import urllib.request
from contextlib import asynccontextmanager
from dataclasses import replace, asdict
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI, Header, HTTPException, WebSocket
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from alerts import ALERT_DIR, AlertManager
from camera import CameraStream
from config import CONFIG_FILE, load_settings
from detector import CameraAI, PersonDetector, PoseDetector, SeatMonitor, WorkstationDetector
from event_store import EventStore, event_db_path
from agent_feed import build_agent_feed
from reid import ReIDService
from reid_api import build_reid_api
from perception import current_frame, event_frames
from workstation_api import build_workstation_api, WorkstationRepository
from h264 import H264Stream
from operations import OperationsPolicy, EvidenceStorage, OperationsService, build_operations_api
from evaluation import build_evaluation_api
from annotations import build_annotation_api
from maintenance import maintenance_lock
import hashlib
from contextlib import suppress

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("app")
# asyncio 子进程回收时的无害告警，避免刷屏
logging.getLogger("asyncio").setLevel(logging.ERROR)

_camera_cfgs, _notify_cfg = load_settings()
detector = PoseDetector(
    model=next((c.detection.model for c in _camera_cfgs), "yolov8n-pose.pt"),
    conf=next((c.detection.conf for c in _camera_cfgs), 0.35),
    imgsz=next((c.detection.imgsz for c in _camera_cfgs), 640),
)
_chair_cfg = next((c.detection for c in _camera_cfgs if c.detection.seats_enabled), None)
chair_detector = (
    WorkstationDetector(_chair_cfg.seat_model, _chair_cfg.seat_conf, _chair_cfg.seat_imgsz)
    if _chair_cfg
    else None
)
# 人体检测补充召回：与姿态模型互补，补上被桌子挡住、关键点缺失的人
_person_cfg = next((c.detection for c in _camera_cfgs if c.detection.person_enabled), None)
person_detector = (
    PersonDetector(_person_cfg.person_model, _person_cfg.person_conf, _person_cfg.person_imgsz)
    if _person_cfg
    else None
)
event_store = EventStore(event_db_path()) if os.environ.get("MONITOR_AGENT_ENABLED") == "1" else None
operations_policy = OperationsPolicy.load(BASE_DIR / 'config' / 'operations.json')
evidence_storage = EvidenceStorage(ALERT_DIR, operations_policy)
alerts = AlertManager(_notify_cfg, store=event_store, evidence_storage=evidence_storage)
cameras: dict[str, CameraStream] = {c.id: CameraStream(c) for c in _camera_cfgs}
videos: dict[str, H264Stream] = {c.id: H264Stream(c) for c in _camera_cfgs}
detect_streams: dict[str, CameraStream] = {}
ais: dict[str, "CameraAI"] = {}
reid = ReIDService()
# 同一路 RTSP 同时承担 H.264 直通预览和 AI 检测时，保留一个内部订阅，
# 让检测源持续取帧，浏览器预览不必退回高延迟 MJPEG。
_internal_detection_queues: dict[str, asyncio.Queue] = {}
log.info("已加载 %d 路摄像头: %s", len(cameras), ", ".join(cameras) or "-")

# 告警视频留存：告警时刻前后各留 10 秒
CLIP_PRE = 10.0
CLIP_POST = 10.0


async def _record_clip(cam_id: str, alert_id: str, ts: float) -> Path | None:
    """等告警后 10 秒，从直通流环形缓冲里取出前后片段并合成 MP4"""
    video = videos.get(cam_id)
    if video is None:
        return None
    evidence_storage.require_video()
    await asyncio.sleep(CLIP_POST)
    data = video.clip_bytes(ts - CLIP_PRE, ts + CLIP_POST)
    format_args = ["-fflags", "+genpts", "-f", "h264"]
    codec_args = ["-c:v", "copy"]
    suffix = ".h264"
    camera = cameras.get(cam_id)
    if not data and camera and camera.cfg.snapshot_url and not camera.cfg.live_passthrough:
        frames = camera.clip_frames(ts - CLIP_PRE, ts + CLIP_POST)
        if len(frames) >= 2:
            span = frames[-1][0] - frames[0][0]
            fps = min(10, max(0.5, (len(frames) - 1) / max(span, 0.1)))
            data = await asyncio.to_thread(b"".join, (frame for _, frame in frames))
            format_args = ["-f", "mjpeg", "-framerate", f"{fps:.3f}"]
            codec_args = ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-threads", "2"]
            suffix = ".mjpeg"
    if not data:
        log.info("[%s] 告警片段为空（缓冲未覆盖该时刻）", cam_id)
        return None
    evidence_storage.require_video(len(data))
    tmp = ALERT_DIR / f"{alert_id}{suffix}"
    out = ALERT_DIR / f"{alert_id}.mp4"
    partial = out.with_suffix(".mp4.part")
    proc = None
    try:
        await asyncio.to_thread(tmp.write_bytes, data)
        proc = await asyncio.create_subprocess_exec(
            os.environ.get("FFMPEG_BIN", "ffmpeg"),
            "-y", "-hide_banner", "-loglevel", "error",
            *format_args, "-i", str(tmp), *codec_args,
            "-movflags", "+faststart", "-f", "mp4", str(partial),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=30)
        if proc.returncode == 0 and partial.exists():
            partial.replace(out)
            return out
        raise RuntimeError(f"告警片段合成失败（camera={cam_id}, code={proc.returncode}）")
    finally:
        if proc and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
        tmp.unlink(missing_ok=True)
        partial.unlink(missing_ok=True)


alerts.clip_recorder = _record_clip


_incident_tasks = set()


def _schedule_incident(coroutine):
    task = asyncio.create_task(coroutine)
    _incident_tasks.add(task)
    def done(completed):
        _incident_tasks.discard(completed)
        if not completed.cancelled() and completed.exception():
            log.error('事件生命周期更新失败: %s', completed.exception())
    task.add_done_callback(done)


def _on_observation(camera_id, rows, ts, interrupted):
    _schedule_incident(alerts.incidents.observe(camera_id, rows, ts, interrupted))


async def _incident_watchdog():
    while True:
        try:
            await alerts.incidents.expire(time.time())
        except Exception:
            log.exception('事件监测中断巡检失败')
        await asyncio.sleep(1)


def _on_alert(camera, kind: str, message: str, jpeg: bytes, meta: dict | None = None) -> None:
    """由检测线程回调（事件循环线程），异步落库并推送"""
    source = detect_streams.get(camera.id) or cameras[camera.id]
    source_status = source.status()
    detection_config = asdict(cameras[camera.id].cfg.detection)
    revision = hashlib.sha256(json.dumps(detection_config, sort_keys=True).encode()).hexdigest()[:16]
    details = {**(meta or {}), 'detector_configuration': detection_config,
               'configuration_revision': revision, "source_at_event": {
        "state": source_status["state"], "mode": source_status["mode"],
    }}
    _schedule_incident(alerts.record(camera, kind, message, jpeg, details))


class _Fanout:
    """检测结果同时广播给低延迟通道和 MJPEG 回退通道"""

    def __init__(self, *streams) -> None:
        self.id = streams[0].id
        self.name = streams[0].name
        self.streams = streams

    def broadcast_json(self, payload: dict) -> None:
        for stream in self.streams:
            stream.broadcast_json(payload)


for _cam in cameras.values():
    if _cam.cfg.detection.enabled:
        _ai = CameraAI(
            _Fanout(videos[_cam.id], _cam),
            _cam.cfg.detection,
            detector,
            _on_alert,
            chair=chair_detector,
            person=person_detector,
            reid=reid,
        )
        _ai.on_observation = _on_observation
        ais[_cam.id] = _ai
        videos[_cam.id].attach_ai(_ai)  # 只用于状态/ROI 下发，不从这里取帧
        if _cam.cfg.url == (_cam.cfg.detect_url or _cam.cfg.url):
            # 摄像头只允许一路会话（如 cam-05）：显示与检测共用同一条流，
            # 避免第二路 SETUP 被设备拒绝（表现为 5XX）
            _cam.attach_ai(_ai)
        else:
            # 检测单独走主码流(高清)，显示走子码流(低延迟)，归一化坐标天然对齐；
            # fps 提到 8：检测帧更新更勤，框才能跟住走动的人（实际检测频率仍由 interval 控制）
            _det_cfg = replace(
                _cam.cfg,
                url=_cam.cfg.detect_url,
                fps=8,
                # 检测用主码流保留足够像素，同时限制 JPEG 编码开销，
                # 避免高清检测源首帧过慢导致检测流被看门狗重启。
                width=1280,
                quality=4,
            )
            _det = CameraStream(_det_cfg)
            detect_streams[_cam.id] = _det
            _det.attach_ai(_ai)


@asynccontextmanager
async def _monitor_lifespan(_: FastAPI):
    global event_store
    await asyncio.to_thread(reid.load)
    if event_store:
        try:
            await asyncio.to_thread(event_store.initialize)
            await asyncio.to_thread(event_store.recover_recordings, ALERT_DIR)
            await asyncio.to_thread(event_store.recover_incidents)
            recent = await asyncio.to_thread(event_store.list, alerts.max_events, media_only=True)
            alerts.events = list(reversed(recent))
        except Exception:
            log.exception("Agent 事件库启动失败，监控将使用进程内告警记录")
            alerts.store = event_store = None
    # 检测源常驻订阅（必须在事件循环启动后才能创建任务）
    for _det in detect_streams.values():
        _det.subscribe()
    # 告警取证需要连续画面：直通流常驻（无人观看也不停），保持环形缓冲。
    # 共用同一路时通过 CameraStream 常驻取帧，避免打开第二路 RTSP 会话。
    for _cam in cameras.values():
        if _cam.cfg.detection.enabled and _cam.cfg.url != (_cam.cfg.detect_url or _cam.cfg.url):
            videos[_cam.id].start(keepalive=True)
        elif _cam.cfg.detection.enabled:
            _internal_detection_queues[_cam.id] = _cam.subscribe()
    # 后台预热模型，避免第一次检测时卡住；失败不影响视频预览
    if any(c.cfg.detection.enabled for c in cameras.values()):
        asyncio.create_task(asyncio.to_thread(detector.load))
    if person_detector is not None:
        asyncio.create_task(asyncio.to_thread(person_detector.load))
    watchdog = asyncio.create_task(_incident_watchdog())
    yield
    watchdog.cancel()
    with suppress(asyncio.CancelledError):
        await watchdog
    for ai in ais.values():
        ai._closing = True
    for _cid, _queue in list(_internal_detection_queues.items()):
        _cam = cameras.get(_cid)
        if _cam is not None:
            _cam.unsubscribe(_queue)
    _internal_detection_queues.clear()
    await asyncio.gather(
        *(c.aclose() for c in cameras.values()),
        *(v.aclose() for v in videos.values()),
        *(d.aclose() for d in detect_streams.values()),
        return_exceptions=True,
    )
    if _incident_tasks:
        await asyncio.gather(*list(_incident_tasks), return_exceptions=True)
    await alerts.incidents.shutdown()
    await asyncio.to_thread(reid.close)


@asynccontextmanager
async def lifespan(app):
    with maintenance_lock(BASE_DIR):
        async with _monitor_lifespan(app):
            yield


def _evaluation_posts():
    posts = []
    for cid, camera in cameras.items():
        cfg = camera.cfg.detection
        if cfg.workstation_rules:
            posts.extend((cid, post['id']) for post in cfg.workstation_rules if post.get('enabled', True))
        elif cfg.workstations:
            posts.extend((cid, i + 1) for i in range(len(cfg.workstations)))
        elif not cfg.workstations_configured:
            posts.append((cid, None))
    return posts


app = FastAPI(title="多路实时安防监控", lifespan=lifespan)
app.include_router(build_evaluation_api(lambda: event_store, _evaluation_posts))
app.include_router(build_annotation_api(lambda: event_store, ALERT_DIR))
app.include_router(build_agent_feed(lambda: event_store))
app.include_router(build_workstation_api(cameras, ais, lambda: Path(os.environ.get('CAMERAS_FILE') or CONFIG_FILE)))
app.include_router(build_reid_api(reid, {cam.id: cam.name for cam in cameras.values()}))
operations = OperationsService(cameras, videos, detect_streams, ais, lambda: event_store, evidence_storage, operations_policy)
app.include_router(build_operations_api(operations))


@app.middleware("http")
async def _no_store_static(request, call_next):
    """页面与前端脚本禁止缓存，刷新即拿最新版，避免改了代码页面还是旧的"""
    resp = await call_next(request)
    path = request.url.path
    if path == "/" or path.endswith((".js", ".css")):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/cameras")
async def list_cameras() -> dict:
    out = []
    for cid, video in videos.items():
        cam = cameras[cid]
        source = detect_streams.get(cid) or cam
        if not cam.cfg.live_passthrough or (cam.cfg.snapshot_url and (
            cam.cfg.snapshot_primary or cam._snapshot_fallback
        )):
            item = cam.status()
        else:
            item = video.status()
        item["jpeg"] = {
            "state": source.state,
            "fps": round(source._fps, 1),
        }
        out.append(item)
    return {"cameras": out}


@app.post("/api/cameras/{cam_id}/roi")
async def set_roi(cam_id: str, payload: dict) -> dict:
    """设置岗位区域（归一化 x1,y1,x2,y2），立即生效并写回配置文件"""
    cam = cameras.get(cam_id)
    if cam is None:
        raise HTTPException(status_code=404, detail="camera not found")
    raw = payload.get("roi")
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        raise HTTPException(status_code=400, detail="roi 需要 4 个 0~1 的数字")
    try:
        roi = tuple(min(1.0, max(0.0, float(v))) for v in raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="roi 数值非法")
    if roi[0] >= roi[2] or roi[1] >= roi[3]:
        raise HTTPException(status_code=400, detail="roi 需满足 x1<x2 且 y1<y2")
    # 太小的框多半是误拖，会导致岗位区域永远没人、一直误报离岗
    if roi[2] - roi[0] < 0.12 or roi[3] - roi[1] < 0.12:
        raise HTTPException(status_code=400, detail="岗位区域太小，请框大一些")

    try:
        await asyncio.to_thread(WorkstationRepository(Path(os.environ.get('CAMERAS_FILE') or CONFIG_FILE)).save_roi,cam_id,list(roi))
    except (OSError,ValueError):raise HTTPException(503,'岗位区域写入失败，修改尚未应用')
    cam.cfg.detection.roi = roi
    ai = ais.get(cam_id)
    if ai is not None:ai.monitor = SeatMonitor(ai.cfg)
    return {"id": cam_id, "roi": list(roi)}


@app.get("/api/alerts")
async def list_alerts(limit: int = 50) -> dict:
    limit = max(1, min(limit, 200))
    events = alerts.list(limit)
    if event_store:
        try:
            stored = await asyncio.to_thread(event_store.list, limit)
            by_id = {ev["id"]: ev for ev in events + stored}
            events = sorted(by_id.values(), key=lambda ev: ev["ts"], reverse=True)[:limit]
        except Exception:
            log.exception("读取 Agent 事件失败")
    events = [{**ev, "review": {"decision": ev["review"]["decision"]}} if ev.get("review")
              else ev for ev in events]
    return {"alerts": events, "agent_enabled": event_store is not None,
            "review_enabled": bool(event_store and os.environ.get("MONITOR_REVIEW_TOKEN"))}


@app.get("/api/agent/cameras")
async def agent_cameras() -> dict:
    if not event_store:
        raise HTTPException(404)
    items = []
    for cid, camera in cameras.items():
        source = detect_streams.get(cid) or camera
        source_status = source.status()
        preview_status = source_status if source is camera else camera.status()
        ai = ais.get(cid)
        cfg = camera.cfg.detection
        items.append({
            "id": cid, "name": camera.name,
            "preview_state": videos[cid].state if videos[cid].cfg.live_passthrough
                and preview_status["mode"] != "snapshot" else camera.state,
            "detection_state": source_status["state"],
            "detection_mode": source_status["mode"],
            "detection_ready": bool(ai and ai.detector.ready),
            "detection_enabled": bool(cfg.enabled),
            "sleep_seconds": cfg.sleep_seconds, "leave_seconds": cfg.leave_seconds,
            "workstations": [{"id": seat["id"], "box": list(seat["box"])}
                             for seat in ai._seats] if ai else [],
        })
    return {"observed_at": time.time(), "cameras": items}


@app.get("/api/agent/status")
async def agent_status() -> dict:
    if not event_store:
        return {"enabled": False}

    def probe(url):
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=1) as response:
                return json.load(response)
        except Exception:
            return None

    mcp_url = os.environ.get("MONITOR_MCP_URL", "http://127.0.0.1:8001/mcp").rsplit("/mcp", 1)[0]
    a2a_url = os.environ.get("MONITOR_A2A_URL", "http://127.0.0.1:8002").rstrip("/")
    worker_status, card = await asyncio.gather(
        asyncio.to_thread(probe, mcp_url + "/health"),
        asyncio.to_thread(probe, a2a_url + "/.well-known/agent-card.json"),
    )
    return {"enabled": True, "worker": (worker_status or {}).get("worker", "unavailable"),
            "llm": (worker_status or {}).get("llm", {"configured": False}),
            "vision": (worker_status or {}).get("vision", {"configured": False}),
            "a2a": bool(card and card.get("skills")),
            "review_enabled": bool(os.environ.get("MONITOR_REVIEW_TOKEN"))}


@app.get("/api/agent/evidence/{event_id}/frames")
async def agent_event_frames(event_id: str):
    if not event_store or not re.fullmatch(r"[0-9a-f]{12}", event_id):
        raise HTTPException(404, "事件不存在")
    event = await asyncio.to_thread(event_store.get, event_id)
    if not event:
        raise HTTPException(404, "事件不存在")
    return await asyncio.to_thread(event_frames, event, ALERT_DIR)


@app.get("/api/agent/cameras/{camera_id}/frame")
async def agent_camera_frame(camera_id: str):
    if not event_store or camera_id not in cameras:
        raise HTTPException(404, "摄像头不存在")
    source = detect_streams.get(camera_id) or cameras[camera_id]
    latest = source._latest_frame
    if not latest or source.state != "online" or time.time() - latest[0] > 10:
        return {"camera_id": camera_id, "scope": "current", "frames": [], "reason": "no_fresh_frame"}
    frame = await asyncio.to_thread(current_frame, latest[1], latest[0])
    return {"camera_id": camera_id, "scope": "current", "frames": [frame] if frame else []}


class AlertReview(BaseModel):
    decision: Literal["confirmed", "dismissed", "insufficient"]
    note: str = Field(default="", max_length=500)
    reason: Literal['', 'occlusion', 'roi', 'normal_work', 'schedule', 'stream', 'other'] = ''


@app.post("/api/alerts/{alert_id}/review", status_code=202)
async def review_alert(alert_id: str, review: AlertReview,
                       authorization: str = Header(default="")) -> dict:
    configured = os.environ.get("MONITOR_REVIEW_TOKEN")
    if not event_store or not configured:
        raise HTTPException(503, "复核入口未启用")
    expected = f"Bearer {configured}".encode()
    if not hmac.compare_digest(authorization.encode(), expected):
        raise HTTPException(401, "复核密钥无效")
    if not re.fullmatch(r"[0-9a-f]{12}", alert_id):
        raise HTTPException(404, "告警不存在")
    record = {**review.model_dump(), "note": review.note.strip(), "submitted_at": time.time(),
              "operator": os.environ.get("MONITOR_REVIEW_OPERATOR", "值班员")}
    if await asyncio.to_thread(event_store.queue_review, alert_id, record):
        return {"workflow": "review_queued"}
    if not await asyncio.to_thread(event_store.get, alert_id):
        raise HTTPException(404, "告警不存在")
    raise HTTPException(409, "告警当前不可复核，请刷新")


@app.get("/api/alerts/{alert_id}/snapshot")
async def alert_snapshot(alert_id: str) -> FileResponse:
    if not re.fullmatch(r"[0-9a-f]{12}", alert_id):
        raise HTTPException(status_code=400, detail="bad id")
    path = ALERT_DIR / f"{alert_id}.jpg"
    if not path.exists():
        raise HTTPException(status_code=404, detail="snapshot not found")
    return FileResponse(path, media_type="image/jpeg")


@app.get("/api/alerts/{alert_id}/video")
async def alert_video(alert_id: str) -> FileResponse:
    """告警前后各 10 秒的回放片段（告警后约 10 秒生成）"""
    if not re.fullmatch(r"[0-9a-f]{12}", alert_id):
        raise HTTPException(status_code=400, detail="bad id")
    path = ALERT_DIR / f"{alert_id}.mp4"
    if not path.exists():
        raise HTTPException(status_code=404, detail="video not ready")
    return FileResponse(path, media_type="video/mp4")


async def _forward_stream(ws: WebSocket, queue: asyncio.Queue) -> None:
    """转发画面并同时监听断开，流中断时也能及时释放订阅。"""
    async def send_items() -> None:
        while True:
            item = await queue.get()
            if isinstance(item, str):
                await ws.send_text(item)
            else:
                await ws.send_bytes(item)

    async def wait_disconnect() -> None:
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                return

    tasks = [asyncio.create_task(send_items()), asyncio.create_task(wait_disconnect())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@app.websocket("/ws/live/{cam_id}")
async def live_stream(ws: WebSocket, cam_id: str) -> None:
    """低延迟通道：H.264 NAL 二进制直通 + 检测/状态文本消息"""
    video = videos.get(cam_id)
    jpeg = cameras.get(cam_id)
    if video is None or jpeg is None:
        await ws.close(code=4404)
        return

    await ws.accept()
    if (
        jpeg.cfg.snapshot_url
        and jpeg.cfg.snapshot_primary
    ) or not jpeg.cfg.live_passthrough:
        # 抓拍模式没有 H.264 直通，直接让前端走 MJPEG 通道，避免再开第二路 RTSP 会话
        await ws.send_text(
            json.dumps(
                {"type": "meta", "camera": jpeg.status(), "lowLatency": False},
                ensure_ascii=False,
            )
        )
        await ws.close()
        return
    hq = video.subscribe()
    # 检测已有独立的主码流，这里不再额外订阅显示用 JPEG
    jq = None
    await ws.send_text(
        json.dumps(
            {"type": "meta", "camera": video.status(), "lowLatency": True, "accessUnits": True},
            ensure_ascii=False,
        )
    )
    try:
        await _forward_stream(ws, hq)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass
    finally:
        video.unsubscribe(hq)
        if jq is not None:
            jpeg.unsubscribe(jq)


@app.websocket("/ws/cameras/{cam_id}")
async def camera_stream(ws: WebSocket, cam_id: str) -> None:
    camera = cameras.get(cam_id)
    if camera is None:
        await ws.close(code=4404)
        return

    await ws.accept()
    queue = camera.subscribe()
    await ws.send_text(
        json.dumps(
            {"type": "meta", "camera": camera.status()},
            ensure_ascii=False,
        )
    )
    try:
        await _forward_stream(ws, queue)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass  # 客户端断开 / 网络异常，直接结束该连接
    finally:
        camera.unsubscribe(queue)


app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")


if __name__ == "__main__":
    uvicorn.run(
        app,
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        log_level="info",
        timeout_graceful_shutdown=5,
    )
