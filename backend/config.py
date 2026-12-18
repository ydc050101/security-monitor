"""读取配置（config/cameras.json），支持环境变量 CAMERAS_FILE 覆盖路径。

配置分三块：
- defaults / cameras：拉流参数与每路摄像头
- detection：睡岗 / 离岗检测参数（可被单路 cameras[i].detection 覆盖）
- notify：告警推送（邮件 SMTP，可发 QQ 邮箱）
"""
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_FILE = BASE_DIR / "config" / "cameras.json"


@dataclass(slots=True)
class DetectionConfig:
    enabled: bool = True
    interval: float = 1.5  # 每路抽帧检测间隔（秒）
    model: str = "yolov8n-pose.pt"
    conf: float = 0.4
    imgsz: int = 640
    leave_seconds: float = 30.0  # 岗位区域连续无人多久判定离岗
    absence_confirm_seconds: float = 1.0  # 连续无人至少多久才开始累计离岗，过滤短暂漏检
    presence_confirm_seconds: float = 1.0  # 连续有人多久才清除离岗计时，过滤路人/单帧误检
    sleep_seconds: float = 30.0  # 姿态异常持续多久判定睡岗
    still_seconds: float = 12.0  # 睡岗前要求身体基本静止的时长
    sleep_ratio: float = 1.7  # 人体框 宽/高 >= 该值视为横躺
    torso_angle: float = 58.0  # 肩-髋连线与竖直方向夹角 >= 该值视为躯干水平（躺/伏）
    roi: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)  # 归一化 岗位区域
    workstations: list[list[float]] = field(default_factory=list)  # 每个岗位的归一化矩形
    workstation_rules: list[dict] = field(default_factory=list)
    workstations_configured: bool = False
    workstations_require_presence: bool = False  # 初始空位需先确认有人坐过才开始监测
    # 座位自动识别（座位=岗位）：用 COCO 检测模型找椅子，按座位占用判定在岗/离岗/睡岗
    seats_enabled: bool = True
    seat_model: str = "yolov8m.pt"
    seat_conf: float = 0.25
    seat_imgsz: int = 1600
    seat_refresh: float = 5.0  # 每隔多少秒重新识别一次座位
    # 人体检测补充召回：与姿态模型互补，低频运行，专门补姿态漏掉的人
    person_enabled: bool = True
    person_model: str = "yolov8m.pt"
    person_conf: float = 0.25
    person_imgsz: int = 1280
    person_refresh: float = 0.5  # 每隔多少秒跑一次人体检测
    person_hold: float = 0.25  # 一次人体检测的结果在后续帧复用多久（秒），太长人走了框会留


@dataclass(slots=True)
class NotifyConfig:
    enabled: bool = False
    smtp_host: str = "smtp.qq.com"
    smtp_port: int = 465
    ssl: bool = True
    username: str = ""
    password: str = ""
    sender: str = ""
    recipients: list[str] = field(default_factory=list)
    cooldown: float = 300.0  # 同一路同类告警的最小推送间隔（秒）


@dataclass(slots=True)
class CameraConfig:
    id: str
    name: str
    url: str
    fps: int = 12
    width: int = 960
    quality: int = 6
    transport: str = "tcp"
    # H.264 直通预览：关掉后预览走 MJPEG，只保留检测那一路 RTSP 会话，
    # 单会话设备（如 cam-05）更稳，不会再因为预览/检测各开一路把会话占满
    live_passthrough: bool = True
    # 直通流转码：设备子码流不是 H.264（如 HEVC）时，让 h264.py 用 x264 转成 H.264，
    # 这样浏览器仍然走低延迟直通通道，而不是退回逐帧 MJPEG
    transcode: bool = False
    idle_timeout: float = 15.0
    # 检测专用地址：留空则用 url。显示用子码流、检测用主码流可兼顾低延迟与精度
    detect_url: str = ""
    # 抓拍兜底：设备 RTSP 不可用（SETUP 返回 5XX）时，轮询该 HTTP 图片接口取帧
    snapshot_url: str = ""
    # 某些设备的 RTSP 永久不可用，启动时直接使用抓拍。默认先试 RTSP，失败后再兜底抓拍。
    snapshot_primary: bool = False
    snapshot_fps: float = 2.5
    snapshot_timeout: float = 10.0  # 单张抓拍超时（秒），设备忙时给足时间
    detection: DetectionConfig = field(default_factory=DetectionConfig)


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    out.update({k: v for k, v in override.items() if v is not None})
    return out


def _detection(raw: dict) -> DetectionConfig:
    roi = raw.get("roi") or (0.0, 0.0, 1.0, 1.0)
    roi = tuple(float(v) for v in roi)
    if len(roi) != 4:
        roi = (0.0, 0.0, 1.0, 1.0)
    workstations = []
    for box in raw.get("workstations") or []:
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            raise ValueError("岗位区域必须包含四个归一化坐标")
        values = [float(value) for value in box]
        if not (0 <= values[0] < values[2] <= 1 and 0 <= values[1] < values[3] <= 1):
            raise ValueError("岗位区域坐标必须位于 0 到 1 之间且左上小于右下")
        workstations.append(values)
    from duty import normalize_posts
    rules = normalize_posts(raw['workstation_rules']) if 'workstation_rules' in raw else []
    if 'workstation_rules' in raw:workstations=[item['box'] for item in rules]
    return DetectionConfig(
        enabled=bool(raw.get("enabled", True)),
        interval=float(raw.get("interval", 1.5)),
        model=str(raw.get("model", "yolov8n-pose.pt")),
        conf=float(raw.get("conf", 0.4)),
        imgsz=int(raw.get("imgsz", 640)),
        leave_seconds=float(raw.get("leave_seconds", 30.0)),
        absence_confirm_seconds=float(raw.get("absence_confirm_seconds", 1.0)),
        presence_confirm_seconds=float(raw.get("presence_confirm_seconds", 1.0)),
        sleep_seconds=float(raw.get("sleep_seconds", 30.0)),
        still_seconds=float(raw.get("still_seconds", 12.0)),
        sleep_ratio=float(raw.get("sleep_ratio", 1.7)),
        torso_angle=float(raw.get("torso_angle", 58.0)),
        roi=roi,
        workstations=workstations,
        workstation_rules=rules,
        workstations_configured=bool(raw.get("workstations_configured", False) or "workstation_rules" in raw),
        workstations_require_presence=bool(raw.get("workstations_require_presence", False)),
        seats_enabled=bool(raw.get("seats_enabled", True)),
        seat_model=str(raw.get("seat_model", "yolov8m.pt")),
        seat_conf=float(raw.get("seat_conf", 0.25)),
        seat_imgsz=int(raw.get("seat_imgsz", 1600)),
        seat_refresh=float(raw.get("seat_refresh", 5.0)),
        person_enabled=bool(raw.get("person_enabled", True)),
        person_model=str(raw.get("person_model", "yolov8m.pt")),
        person_conf=float(raw.get("person_conf", 0.25)),
        person_imgsz=int(raw.get("person_imgsz", 1920)),
        person_refresh=float(raw.get("person_refresh", 0.6)),
        person_hold=float(raw.get("person_hold", 0.25)),
    )


def load_settings(path: str | Path | None = None) -> tuple[list[CameraConfig], NotifyConfig]:
    """返回 (摄像头列表, 通知配置)"""
    file = Path(os.environ.get("CAMERAS_FILE") or path or CONFIG_FILE)
    data = json.loads(file.read_text(encoding="utf-8"))
    defaults = data.get("defaults", {})
    det_defaults = _merge(
        {
            "enabled": True,
            "interval": 1.5,
            "model": "yolov8n-pose.pt",
            "conf": 0.4,
            "imgsz": 640,
            "leave_seconds": 30.0,
            "absence_confirm_seconds": 1.0,
            "presence_confirm_seconds": 1.0,
            "sleep_seconds": 30.0,
            "still_seconds": 12.0,
            "sleep_ratio": 1.7,
            "torso_angle": 58.0,
            "roi": [0.0, 0.0, 1.0, 1.0],
            "seats_enabled": True,
            "seat_model": "yolov8m.pt",
            "seat_conf": 0.25,
            "seat_imgsz": 1600,
            "seat_refresh": 5.0,
            "person_enabled": True,
            "person_model": "yolov8m.pt",
            "person_conf": 0.25,
            "person_imgsz": 1280,
            "person_refresh": 0.5,
            "person_hold": 0.25,
        },
        data.get("detection") or {},
    )

    cameras: list[CameraConfig] = []
    for item in data.get("cameras", []):
        if not item.get("enabled", True):
            continue
        det_raw = _merge(det_defaults, item.get("detection") or {})
        cameras.append(
            CameraConfig(
                id=str(item["id"]),
                name=item.get("name") or str(item["id"]),
                url=item["url"],
                fps=int(item.get("fps", defaults.get("fps", 12))),
                width=int(item.get("width", defaults.get("width", 960))),
                quality=int(item.get("quality", defaults.get("quality", 6))),
                transport=item.get("transport", defaults.get("transport", "tcp")),
                live_passthrough=bool(
                    item.get("live_passthrough", defaults.get("live_passthrough", True))
                ),
                transcode=bool(item.get("transcode", defaults.get("transcode", False))),
                detect_url=item.get("detect_url") or "",
                snapshot_url=item.get("snapshot_url")
                or defaults.get("snapshot_url", ""),
                snapshot_primary=bool(
                    item.get("snapshot_primary", defaults.get("snapshot_primary", False))
                ),
                snapshot_fps=float(
                    item.get("snapshot_fps", defaults.get("snapshot_fps", 2.5))
                ),
                snapshot_timeout=float(
                    item.get("snapshot_timeout", defaults.get("snapshot_timeout", 10.0))
                ),
                idle_timeout=float(
                    item.get("idle_timeout", defaults.get("idle_timeout", 15))
                ),
                detection=_detection(det_raw),
            )
        )

    notify_raw = data.get("notify") or {}
    notify = NotifyConfig(
        enabled=bool(notify_raw.get("enabled", False)),
        smtp_host=str(notify_raw.get("smtp_host", "smtp.qq.com")),
        smtp_port=int(notify_raw.get("smtp_port", 465)),
        ssl=bool(notify_raw.get("ssl", True)),
        username=str(notify_raw.get("username", "")),
        password=str(notify_raw.get("password", "")),
        sender=str(notify_raw.get("sender") or notify_raw.get("username", "")),
        recipients=[str(x) for x in (notify_raw.get("recipients") or [])],
        cooldown=float(notify_raw.get("cooldown", 300.0)),
    )
    # 环境变量优先：避免把 QQ 邮箱授权码写进配置文件
    #   QQ_MAIL_USER=xxx@qq.com  QQ_MAIL_AUTH_CODE=授权码  ALERT_TO=接收邮箱(可逗号分隔)
    _user = os.environ.get("QQ_MAIL_USER") or os.environ.get("SMTP_USER") or ""
    _pass = os.environ.get("QQ_MAIL_AUTH_CODE") or os.environ.get("SMTP_PASS") or ""
    if _user and _pass:
        notify.enabled = True
        notify.username = _user
        notify.password = _pass
        notify.sender = notify.sender or _user
        _to = os.environ.get("ALERT_TO", "")
        notify.recipients = [x.strip() for x in _to.split(",") if x.strip()] or [_user]
    return cameras, notify
