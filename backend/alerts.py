"""告警管理：事件记录、截图、录像和邮件推送（SMTP / QQ 邮箱）

- 每条告警保存一张现场截图到 data/alerts/，可通过 /api/alerts/{id}/snapshot 查看
- 邮件推送带冷却：同一路同类告警 cooldown 秒内不重复发信
- SMTP 发送在线程池执行，不阻塞视频分发
"""
import asyncio
import io
import logging
import smtplib
import ssl
import time
import uuid
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path

from config import NotifyConfig
from event_store import EventStore
from operations import StorageBlocked
from incidents import IncidentTracker

BASE_DIR = Path(__file__).resolve().parent.parent
ALERT_DIR = BASE_DIR / "data" / "alerts"

log = logging.getLogger("alerts")

# 截图标注用的中文字体（取第一个存在的）
_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
)


def _font(size: int):
    from PIL import ImageFont

    for path in _FONT_CANDIDATES:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _dashed_rect(draw, box, color, width=4, dash=14) -> None:
    """画虚线框：离岗时用来框出岗位区域（区域里没人，只能标区域）"""
    x1, y1, x2, y2 = box
    for x in range(int(x1), int(x2), dash * 2):
        draw.line([(x, y1), (min(x + dash, x2), y1)], fill=color, width=width)
        draw.line([(x, y2), (min(x + dash, x2), y2)], fill=color, width=width)
    for y in range(int(y1), int(y2), dash * 2):
        draw.line([(x1, y), (x1, min(y + dash, y2))], fill=color, width=width)
        draw.line([(x2, y), (x2, min(y + dash, y2))], fill=color, width=width)


def annotate(jpeg: bytes, kind: str, marks: list[dict], roi: list[float] | None) -> bytes:
    """在告警截图上标出「谁」：所有人编号（绿框），当事人红框加标签"""
    from PIL import Image, ImageDraw

    im = Image.open(io.BytesIO(jpeg)).convert("RGB")
    w, h = im.size
    draw = ImageDraw.Draw(im)
    tag_font = _font(max(15, int(h * 0.026)))

    def tag(box_xy, text, color, target=False):
        x1, y1 = box_xy
        tw = draw.textlength(text, font=tag_font)
        th = int(h * 0.04)
        draw.rectangle([x1, max(0, y1 - th), x1 + tw + 12, y1], fill=color)
        draw.text((x1 + 6, max(0, y1 - th + 2)), text, font=tag_font, fill=(255, 255, 255))

    # 先画其他人：绿框 + 编号，方便对照「第几个人」
    for m in marks:
        bx1, by1, bx2, by2 = m["box"]
        px = [bx1 * w, by1 * h, bx2 * w, by2 * h]
        if m.get("target"):
            continue
        draw.rectangle(px, outline=(34, 197, 94), width=2)
        tag((px[0], px[1]), f"{m['label']}", (34, 197, 94))

    # 再画当事人：红框 + 「睡岗」标签
    for m in marks:
        if not m.get("target"):
            continue
        bx1, by1, bx2, by2 = m["box"]
        px = [bx1 * w, by1 * h, bx2 * w, by2 * h]
        draw.rectangle(px, outline=(239, 68, 68), width=5)
        text = f"{m['label']}号 睡岗" if kind == "sleep" else "睡岗"
        tag((px[0], px[1]), text, (239, 68, 68), target=True)

    # 离岗：没有当事人，用虚线框出岗位区域
    if kind == "leave" and roi:
        rx1, ry1, rx2, ry2 = [roi[0] * w, roi[1] * h, roi[2] * w, roi[3] * h]
        _dashed_rect(draw, (rx1, ry1, rx2, ry2), (239, 68, 68))
        tag((rx1, ry1), "离岗 · 岗位区域无人", (239, 68, 68))

    out = io.BytesIO()
    im.save(out, format="JPEG", quality=88)
    return out.getvalue()


class AlertManager:
    def __init__(self, notify: NotifyConfig, max_events: int = 200,
                 store: EventStore | None = None, evidence_storage=None) -> None:
        self.notify = notify
        self.events: list[dict] = []
        self.max_events = max_events
        self._last_push: dict[tuple[str, str, int | None], float] = {}
        self.store = store
        self.evidence_storage = evidence_storage
        # 由 app 注入：async (camera_id, alert_id, ts) -> Path | None
        # 负责截取告警前后各 10 秒的视频片段
        self.incidents = IncidentTracker(self)
        self.clip_recorder = None
        ALERT_DIR.mkdir(parents=True, exist_ok=True)

    # ---------- 记录 ----------

    async def record(self, camera, kind, message, jpeg, meta=None):
        # Older callers without post metadata retain their independent-event behavior.
        tracked = meta is not None and 'workstation_id' in meta
        async with self.incidents.lock:
            key = self.incidents.key(camera.id, kind, (meta or {}).get('workstation_id'))
            existing = self.incidents.active.get(key) if tracked else None
            now = time.time()
            if existing and now - existing['incident']['last_observed_at'] <= 10:
                incident = existing['incident']
                incident.update(state='active', last_observed_at=now, last_abnormal_at=now,
                                occurrences=incident['occurrences'] + 1)
                incident.pop('recovery_since', None)
                incident['duration_seconds'] = max(incident['duration_seconds'], (meta or {}).get('duration_seconds') or 0)
                await self.incidents.persist(existing, True)
                return existing
            if existing:
                await self.incidents.finish(key, 'interrupted', existing['incident']['last_observed_at'], 'observations_stale')
            event = await self._record(camera, kind, message, jpeg, meta)
            if tracked:
                duration = max(0, (meta or {}).get('duration_seconds') or 0)
                event['incident'] = {'state': 'active', 'started_at': event['ts'] - duration,
                    'triggered_at': event['ts'], 'last_observed_at': event['ts'],
                    'last_abnormal_at': event['ts'], 'duration_seconds': duration, 'occurrences': 1}
                await self.incidents.persist(event, True)
                self.incidents.active[key] = event
            return event

    async def _record(
        self,
        camera,
        kind: str,
        message: str,
        jpeg: bytes | None,
        meta: dict | None = None,
    ) -> dict:
        alert_id = uuid.uuid4().hex[:12]
        ts = time.time()
        snapshot_path = ALERT_DIR / f"{alert_id}.jpg"
        snapshot_status = 'ready' if jpeg else 'unavailable'
        if jpeg and self.evidence_storage and not self.evidence_storage.permit_snapshot(len(jpeg)*3):
            jpeg = None
            snapshot_status = 'storage_blocked'
            log.warning('证据空间不足，跳过截图并保留告警记录。')
        if jpeg:
            # 在截图上标出当事人（红框+编号/离岗区域），再落盘和发邮件
            try:
                data = await asyncio.to_thread(
                    annotate,
                    jpeg,
                    kind,
                    (meta or {}).get("marks") or [],
                    (meta or {}).get("roi"),
                )
            except Exception as exc:
                log.warning("告警截图标注失败: %s", exc)
                data = jpeg
            try:
                if self.evidence_storage and not self.evidence_storage.permit_snapshot(len(data)):
                    raise StorageBlocked('截图写入前存储空间不足')
                await asyncio.to_thread(snapshot_path.write_bytes, data)
            except (OSError, StorageBlocked) as exc:
                log.warning("保存告警截图失败: %s", exc)
                jpeg = None
                snapshot_status = 'storage_blocked' if isinstance(exc, StorageBlocked) else 'failed'

        event = {
            "id": alert_id,
            "ts": ts,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
            "camera_id": camera.id,
            "camera_name": camera.name,
            "kind": kind,
            "message": message,
            "snapshot": f"/api/alerts/{alert_id}/snapshot" if jpeg else "",
            "snapshot_status": snapshot_status,
            "video": "",
            "video_status": "pending" if self.clip_recorder else "unavailable",
            "workstation_id": (meta or {}).get("workstation_id"),
            "workstation_name": (meta or {}).get("workstation_name"),
            "duration_seconds": (meta or {}).get("duration_seconds"),
            "threshold_seconds": (meta or {}).get("threshold_seconds"),
            "source_at_event": (meta or {}).get("source_at_event"),
            "configuration_revision": (meta or {}).get("configuration_revision"),
            "detector_configuration": (meta or {}).get("detector_configuration"),
            "perception_at_event": {
                "objects": [{"class": "person", "box": mark["box"],
                             "local_label": mark.get("label"), "candidate_target": bool(mark.get("target"))}
                            for mark in ((meta or {}).get("marks") or [])[:50]],
                "roi": (meta or {}).get("roi"), "coordinates": "normalized_xyxy",
                "source": "yolo_detection_and_posture_rules",
            },
        }
        if self.store:
            try:
                await asyncio.to_thread(self.store.add, event)
            except Exception:
                log.exception("写入 Agent 事件失败: %s", alert_id)
        self.events.append(event)
        if len(self.events) > self.max_events:
            # This bound only limits memory/UI size. Evidence files and durable
            # records must survive the 201st event, including pending reviews.
            self.events = self.events[-self.max_events :]

        log.warning("ALERT %s", message)

        # 先截取告警前后视频，再发通知（邮件里可附上片段）
        asyncio.create_task(self._dispatch(event))
        return event

    async def _dispatch(self, event: dict) -> None:
        if self.clip_recorder is not None:
            status = "unavailable"
            url = ""
            try:
                path = await self.clip_recorder(event["camera_id"], event["id"], event["ts"])
                if path is not None:
                    status = "ready"
                    url = f"/api/alerts/{event['id']}/video"
                    if event["video_status"] == "expired":
                        path.unlink(missing_ok=True)
            except StorageBlocked:
                status = "storage_blocked"
                log.warning('证据空间不足，告警录像未写入，事件仍可复核。')
            except Exception as exc:
                status = "failed"
                log.warning("告警片段生成失败: %s", exc)
            if event["video_status"] != "expired":
                event["video"], event["video_status"] = url, status
                if self.store:
                    try:
                        await asyncio.to_thread(self.store.update_video, event["id"], status, url)
                    except Exception:
                        log.exception("写入录像状态失败: %s", event["id"])
        if self._should_push(event["camera_id"], event["kind"], event.get("workstation_id")):
            await self._send_mail(event)

    def list(self, limit: int = 50) -> list[dict]:
        return [{k: v for k, v in event.items() if not k.startswith("_")}
                for event in reversed(self.events[-limit:])]

    def _should_push(self, camera_id: str, kind: str, workstation_id=None) -> bool:
        if not self.notify.enabled or not self.notify.password or not self.notify.recipients:
            return False
        key = (camera_id, kind, workstation_id)
        now = time.time()
        last = self._last_push.get(key, 0.0)
        if now - last < self.notify.cooldown:
            return False
        self._last_push[key] = now
        return True

    # ---------- 邮件 ----------

    async def _send_mail(self, event: dict) -> None:
        try:
            await asyncio.to_thread(self._send_mail_sync, event)
            log.info("告警邮件已发送: %s", event["message"])
        except Exception as exc:
            log.warning("告警邮件发送失败: %s", exc)

    def _send_mail_sync(self, event: dict) -> None:
        cfg = self.notify
        label = "离岗" if event["kind"] == "leave" else "睡岗"
        msg = EmailMessage()
        msg["Subject"] = f"【安防告警】{event['camera_name']} {label} - {event['time']}"
        msg["From"] = cfg.sender or cfg.username
        msg["To"] = ", ".join(cfg.recipients)
        msg["Date"] = formatdate(localtime=True)
        msg.set_content(
            f"摄像头：{event['camera_name']}（{event['camera_id']}）\n"
            f"告警类型：{label}\n"
            f"时间：{event['time']}\n"
            f"描述：{event['message']}\n"
        )
        snapshot = ALERT_DIR / f"{event['id']}.jpg"
        if snapshot.exists():
            msg.add_attachment(
                snapshot.read_bytes(),
                maintype="image",
                subtype="jpeg",
                filename=f"{event['id']}.jpg",
            )
        # QQ 邮箱单封上限较大，20MB 以内直接附带前后各 10 秒的片段
        video = ALERT_DIR / f"{event['id']}.mp4"
        if video.exists() and video.stat().st_size <= 20 * 1024 * 1024:
            msg.add_attachment(
                video.read_bytes(),
                maintype="video",
                subtype="mp4",
                filename=f"{event['id']}.mp4",
            )

        if cfg.ssl:
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=15, context=ctx) as smtp:
                smtp.login(cfg.username, cfg.password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(cfg.username, cfg.password)
                smtp.send_message(msg)
