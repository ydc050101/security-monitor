"""睡岗 / 离岗检测

流程：
1. CameraStream 每收到一帧 JPEG，按 interval 抽帧交给 CameraAI；
2. CameraAI 把帧丢进单线程线程池，用 YOLOv8n-pose 推理人体框 + 17 个关键点；
3. SeatMonitor 状态机根据「岗位区域(ROI)内是否有人」与「姿态是否像躺卧/伏桌」，
   累计时长后触发离岗 / 睡岗告警；
4. 检测结果通过 WebSocket 文本消息推给前端画框，告警交给 AlertManager 落库 + 邮件推送。

模型只在第一次检测时加载；加载失败不影响视频预览，只是检测降级为不可用。
"""
import asyncio
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from math import ceil

from duty import evaluate_duty, legacy_posts
from config import DetectionConfig
from torch_runtime import load_torch

BASE_DIR = Path(__file__).resolve().parent.parent
MODEL_DIR = BASE_DIR / "models"

log = logging.getLogger("detect")

# COCO 17 点关键点索引
L_SHO, R_SHO, L_HIP, R_HIP = 5, 6, 11, 12
L_WRI, R_WRI = 9, 10  # 手腕：用于区分「伏案在写字/打字」和真正睡着
HEAD_KPS = (0, 1, 2, 3, 4)  # 鼻、双眼、双耳
HEAD_CONF = 0.45  # 头部关键点置信度低于该值时不参与判定（背对镜头时关键点本身就不可靠）

# 共享模型推理锁：两个执行线程同时调用同一个 YOLO 实例会抢 predictor，串行化更稳
_MODEL_LOCK = threading.Lock()

# 每路最多保留一个待处理帧。线程数开到摄像头数，让过期任务能尽快被
# 丢弃，避免某一路推理排队把其他路的检测框拖旧。
_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="pose")
_MAX_DETECT_AGE = 0.35

# 推理设备：有 CUDA 就整块用 GPU，没有则退回 CPU（结果缓存，只探测一次）
_DEVICE: str | None = None
_DEVICE_LOCK = threading.Lock()


def _prefer_engine(path: str) -> str:
    """同目录有 INT8 TensorRT 引擎（.engine）时优先用引擎，回退到 .pt"""
    p = Path(path)
    engine = p.with_suffix(".engine")
    return str(engine) if engine.exists() else str(p)


def pick_device() -> str:
    """返回 ultralytics 的 device 参数："0" 表示第 0 块 GPU，"cpu" 表示 CPU"""
    global _DEVICE
    if _DEVICE is not None:
        return _DEVICE
    with _DEVICE_LOCK:
        if _DEVICE is not None:
            return _DEVICE
        try:
            torch = load_torch()

            if torch.cuda.is_available():
                _DEVICE = "0"
                log.info(
                    "检测使用 GPU: %s (compute capability %s)",
                    torch.cuda.get_device_name(0),
                    ".".join(str(v) for v in torch.cuda.get_device_capability(0)),
                )
            else:
                _DEVICE = "cpu"
                log.info("未检测到可用 GPU，检测使用 CPU")
        except Exception as exc:  # 没装 torch 或驱动异常
            _DEVICE = "cpu"
            log.warning("GPU 探测失败，回退 CPU: %s", exc)
        return _DEVICE


class PoseDetector:
    """YOLOv8n-pose 封装（懒加载，加载失败时 ready=False 但服务照常跑）"""

    def __init__(self, model: str, conf: float, imgsz: int) -> None:
        self.model_path = model if ("/" in model or "\\" in model) else str(MODEL_DIR / model)
        self.conf = conf
        self.imgsz = imgsz
        self.error = ""
        self.model = None
        self.device = "cpu"
        self._lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self.model is not None

    def load(self) -> None:
        """加载模型（阻塞，约数秒；放在后台线程调用，也可在第一次检测时惰性触发）"""
        if self.model is not None:
            return
        with self._lock:
            if self.model is not None:
                return
            try:
                torch = load_torch()
                from ultralytics import YOLO  # noqa: PLC0415  延迟导入，缩短启动
                import cv2

                # 限制 OpenCV / Torch 的线程池：它们默认开多线程且空转自旋，
                # 5 路检测下会白占好几个 CPU 核，反而拖慢视频分发
                cv2.setNumThreads(1)
                torch.set_num_threads(1)

                self.device = pick_device()
                Path(self.model_path).parent.mkdir(parents=True, exist_ok=True)
                self.model = YOLO(_prefer_engine(self.model_path))
                log.info("姿态模型已加载: %s（设备 %s）", self.model_path, self.device)
            except Exception as exc:  # 没装 torch / 模型下载失败
                self.error = f"{type(exc).__name__}: {exc}"
                log.warning("姿态模型加载失败，睡岗/离岗检测不可用: %s", self.error)

    def infer(self, jpeg: bytes) -> dict | None:
        """返回检测结果；空画面返回空 persons，推理失败才返回 None。"""
        if self.model is None:
            self.load()
            if self.model is None:
                return None
        import cv2
        import numpy as np

        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        h, w = img.shape[:2]
        with _MODEL_LOCK:
            results = self.model.predict(
                img,
                imgsz=self.imgsz,
                conf=self.conf,
                device=self.device,
                verbose=False,
            )
        if not results:
            return {"person": None, "persons": [], "people": 0, "width": w, "height": h}
        res = results[0]
        boxes = res.boxes
        kps = res.keypoints
        if boxes is None or len(boxes) == 0:
            return {"person": None, "persons": [], "people": 0, "width": w, "height": h}

        xyxy = boxes.xyxy.cpu().numpy()
        scores = boxes.conf.cpu().numpy()
        kp_xy = kps.xy.cpu().numpy() if kps is not None else None
        kp_conf = kps.conf.cpu().numpy() if kps is not None and kps.conf is not None else None

        people = []
        for i in range(len(xyxy)):
            box = [float(v) for v in xyxy[i][:4]]
            kp = []
            if kp_xy is not None and i < len(kp_xy):
                for j in range(len(kp_xy[i])):
                    c = float(kp_conf[i][j]) if kp_conf is not None else 1.0
                    kp.append([float(kp_xy[i][j][0]), float(kp_xy[i][j][1]), c])
            # 低置信度框只有在关键点也几乎不可见时才过滤。这样能去掉
            # 桌椅/阴影造成的伪人体，同时保留被遮挡的真实人员。
            if float(scores[i]) < 0.28 and sum(1 for q in kp if q[2] >= 0.3) < 4:
                continue
            people.append({"box": box, "kp": kp, "score": float(scores[i])})

        # 过滤掉极小的远距离目标：这种框的骨架基本不可靠，留下的框也容易变成"人走了框还在"
        min_h = 0.03 * h
        people = [p for p in people if (p["box"][3] - p["box"][1]) >= min_h]
        if not people:
            return {"person": None, "persons": [], "people": 0, "width": w, "height": h}

        # 选面积最大的人（离镜头最近，最可能是岗位人员）
        def area(p: dict) -> float:
            b = p["box"]
            return (b[2] - b[0]) * (b[3] - b[1])

        best = max(people, key=area)
        return {
            "person": best,
            "persons": people,  # 全部人体框，状态机按岗位区域筛选
            "people": len(people),
            "width": w,
            "height": h,
        }


class WorkstationDetector:
    """COCO 目标检测模型，只取显示器和笔记本，用于自动发现"有电脑的岗位座位" """

    WORK_CLASSES = (62, 63)  # 62 = tv/显示器, 63 = laptop/笔记本

    def __init__(self, model: str, conf: float, imgsz: int) -> None:
        self.model_path = model if ("/" in model or "\\" in model) else str(MODEL_DIR / model)
        self.conf = conf
        self.imgsz = imgsz
        self.error = ""
        self.model = None
        self.device = "cpu"
        self._lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self.model is not None

    def load(self) -> None:
        if self.model is not None:
            return
        with self._lock:
            if self.model is not None:
                return
            try:
                torch = load_torch()
                from ultralytics import YOLO  # noqa: PLC0415
                import cv2

                cv2.setNumThreads(1)
                torch.set_num_threads(1)
                self.device = pick_device()
                # 工位模型未做 INT8 导出（输入尺寸与人体模型不同），继续用 .pt
                self.model = YOLO(self.model_path)
                log.info("工位（电脑）检测模型已加载: %s（设备 %s）", self.model_path, self.device)
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                log.warning("工位检测模型加载失败，工位识别不可用: %s", self.error)

    def detect(self, jpeg: bytes) -> dict | None:
        """返回归一化的电脑/显示器框列表；模型不可用返回 None"""
        if self.model is None:
            self.load()
            if self.model is None:
                return None
        import cv2
        import numpy as np

        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        h, w = img.shape[:2]
        with _MODEL_LOCK:
            results = self.model.predict(
                img,
                imgsz=self.imgsz,
                conf=self.conf,
                classes=list(self.WORK_CLASSES),
                device=self.device,
                verbose=False,
            )
        boxes: list[list[float]] = []
        if results and results[0].boxes is not None:
            for b in results[0].boxes.xyxy.cpu().numpy():
                x1, y1, x2, y2 = (float(v) for v in b[:4])
                # 太小的显示器多半是远景误检，不参与岗位判定
                if y2 - y1 < 0.02 * h or x2 - x1 < 0.01 * w:
                    continue
                boxes.append([x1 / w, y1 / h, x2 / w, y2 / h])
        return {"boxes": boxes, "width": w, "height": h}


class PersonDetector:
    """COCO 检测模型，只取 person(0)，用来补姿态模型漏掉的人。

    姿态模型主要看关键点，被桌子挡住下半身、只露一小块的人容易整框丢失；
    这里用通用检测模型做互补召回，低频运行（默认 1 秒一次），结果在后续帧里复用，
    与姿态框重叠的会被丢弃，不会重复画框。返回像素坐标，和姿态框同一套坐标系。
    """

    PERSON_CLASS = (0,)  # COCO person

    def __init__(self, model: str, conf: float, imgsz: int) -> None:
        self.model_path = model if ("/" in model or "\\" in model) else str(MODEL_DIR / model)
        self.conf = conf
        self.imgsz = imgsz
        self.error = ""
        self.model = None
        self.device = "cpu"
        self._lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self.model is not None

    def load(self) -> None:
        if self.model is not None:
            return
        with self._lock:
            if self.model is not None:
                return
            try:
                torch = load_torch()
                from ultralytics import YOLO  # noqa: PLC0415
                import cv2

                cv2.setNumThreads(1)
                torch.set_num_threads(1)
                self.device = pick_device()
                self.model = YOLO(_prefer_engine(self.model_path))
                log.info("人体检测模型已加载: %s（设备 %s）", self.model_path, self.device)
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                log.warning("人体检测模型加载失败，互补召回不可用: %s", self.error)

    def detect(self, jpeg: bytes) -> dict | None:
        """返回像素坐标的人体框 [(x1,y1,x2,y2,score), ...]；模型不可用返回 None"""
        if self.model is None:
            self.load()
            if self.model is None:
                return None
        import cv2
        import numpy as np

        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        h, w = img.shape[:2]
        with _MODEL_LOCK:
            results = self.model.predict(
                img,
                imgsz=self.imgsz,
                conf=self.conf,
                classes=list(self.PERSON_CLASS),
                device=self.device,
                verbose=False,
            )
        boxes: list[list[float]] = []
        if results and results[0].boxes is not None:
            res = results[0].boxes
            xyxy = res.xyxy.cpu().numpy()
            scores = res.conf.cpu().numpy()
            for i, b in enumerate(xyxy):
                x1, y1, x2, y2 = (float(v) for v in b[:4])
                # 和姿态模型保持同样的最小高度，过滤远景噪点
                if y2 - y1 < 0.03 * h or x2 - x1 < 0.008 * w:
                    continue
                boxes.append([x1, y1, x2, y2, float(scores[i])])
        return {"boxes": boxes, "width": w, "height": h}


def _pt(kp: list, idx: int) -> tuple[float, float] | None:
    if len(kp) <= idx or kp[idx][2] < 0.3:
        return None
    return kp[idx][0], kp[idx][1]


def _mid(kp: list, a: int, b: int) -> tuple[float, float] | None:
    pts = [p for p in (_pt(kp, a), _pt(kp, b)) if p]
    if not pts:
        return None
    return (
        sum(p[0] for p in pts) / len(pts),
        sum(p[1] for p in pts) / len(pts),
    )


def _iou(a: list, b: list) -> float:
    """两个人体框的交并比，用于跨帧把同一个人连成一条轨迹"""
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    area = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1])
    union = area - inter
    return inter / union if union > 0 else 0.0


def _box_area(b: list) -> float:
    return max(b[2] - b[0], 0.0) * max(b[3] - b[1], 0.0)


def _same_person(a: list, b: list) -> bool:
    """IoU 不够但中心、尺寸接近时也算同一人：姿态框逐帧抖动会掉 IoU，避免画出重叠框"""
    if _iou(a, b) >= 0.3:
        return True
    aw, ah = max(a[2] - a[0], 1.0), max(a[3] - a[1], 1.0)
    bw, bh = max(b[2] - b[0], 1.0), max(b[3] - b[1], 1.0)
    if not (0.6 <= ah / bh <= 1.7 and 0.5 <= aw / bw <= 2.0):
        return False
    ax, ay = (a[0] + a[2]) / 2, (a[1] + a[3]) / 2
    bx, by = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    return abs(ax - bx) <= 0.35 * max(aw, bw) and abs(ay - by) <= 0.35 * max(ah, bh)


def analyze_posture(person: dict, cfg: DetectionConfig) -> dict:
    """根据躯干角度、人体框形状、头部位置判定是否像睡岗。

    满足以下任一条件才判为姿态异常：
    - 躯干明显水平（躺、趴）：肩-髋连线与竖直方向夹角够大，且肩髋没有明显高度差；
    - 人体框横长（横躺）；
    - 头部关键点清晰可见且低于肩线（低头伏桌）。
    背对镜头（头部关键点不可靠）不会单独触发，避免误报。
    """
    b = person["box"]
    kp = person["kp"]
    bw, bh = max(b[2] - b[0], 1.0), max(b[3] - b[1], 1.0)
    ratio = bw / bh

    sho = _mid(kp, L_SHO, R_SHO)
    hip = _mid(kp, L_HIP, R_HIP)
    torso_angle: float | None = None
    torso_flat = False
    if sho is not None and hip is not None:
        dx = abs(hip[0] - sho[0])
        dy = abs(hip[1] - sho[1])
        torso_angle = math.degrees(math.atan2(dx, max(dy, 1e-6)))
        # 躯干越接近水平，肩髋的垂直落差越小；再用框宽做参照，排除侧身站立
        torso_flat = torso_angle >= cfg.torso_angle and dy <= max(0.45 * bw, 0.3 * bh)

    # 横躺只认「肩髋可见且躯干接近水平」的宽框：
    # 两人重叠被合成一个宽框、或侧面站立时框也会变宽，靠躯干角度排除
    wide_box = (
        ratio >= cfg.sleep_ratio
        and torso_angle is not None
        and torso_angle >= max(40.0, cfg.torso_angle * 0.7)
    )

    # 头明显低于肩线 => 伏桌/趴睡（普通伏案办公头仍在肩线以上，不会触发）
    head_pts = [kp[i] for i in HEAD_KPS if len(kp) > i and kp[i][2] >= HEAD_CONF]
    head_droop = False
    head_droop_soft = False
    head_angle: float | None = None
    if head_pts and sho is not None:
        head_y = sum(p[1] for p in head_pts) / len(head_pts)
        head_x = sum(p[0] for p in head_pts) / len(head_pts)
        # 头明显低于肩线 => 伏桌/趴睡。不再额外要求"低到髋部"：
        # 坐着时髋部经常被桌子挡住，旧条件会把真正趴睡的人漏掉。
        head_droop = head_y >= sho[1] + 0.16 * bh
        # 头部相对肩线的张开角度：正常抬头接近 0°，低头/前伸会明显变大。
        # 用于补充「低头伏案」这一类：头只是略低于肩线，但角度已经很大。
        dy = max(sho[1] - head_y, 0.0)
        head_angle = math.degrees(math.atan2(abs(head_x - sho[0]), dy + 1e-6))
        head_droop_soft = (
            head_y >= sho[1] + 0.16 * bh
            and head_angle >= 40.0
            and torso_angle is not None
            and torso_angle >= max(35.0, cfg.torso_angle * 0.65)
        )

    # 单独低头不能作为睡岗证据：正常看手机、看文件、短暂伏案都会满足
    # head_droop。只有同时有躯干倾斜/水平证据时才进入睡岗候选，降低误报；
    # 躺卧和横躺仍由 torso_flat / wide_box 直接保留，避免漏检。
    head_sleep = bool(
        (head_droop or head_droop_soft)
        and torso_angle is not None
        and torso_angle >= max(35.0, cfg.torso_angle * 0.6)
    )

    return {
        "sleeping": bool(torso_flat or wide_box or head_sleep),
        "torso_flat": torso_flat,
        "wide_box": wide_box,
        "head_droop": head_droop,
        "head_droop_soft": head_droop_soft,
        "torso_angle": None if torso_angle is None else round(torso_angle, 1),
        "head_angle": None if head_angle is None else round(head_angle, 1),
        "ratio": round(ratio, 2),
    }


class SeatMonitor:
    """岗位状态机：离岗 / 睡岗计时与告警触发"""

    def __init__(self, cfg: DetectionConfig) -> None:
        self.cfg = cfg
        self._absent_s = 0.0  # 连续离岗秒数（带衰减，偶发漏检不会清零）
        self._sleep_s = 0.0  # 确认睡岗后的累计秒数
        self._sleep_score = 0.0  # 睡岗姿态的平滑置信度，抑制单帧抖动
        self._last_ts: float | None = None
        self._last_alert: dict[str, float] = {}
        self._absent_frames = 0
        self._present_frames = 0
        self._awake_frames = 0
        # 只跟踪一个睡岗目标的位置，避免同一画面里的不同人被混成一个人
        self._sleep_center: tuple[float, float] | None = None
        self._sleep_still_s = 0.0
        self._sleep_misses = 0
        # 手腕位置与时间：手一直在动（打字/写字）时不算静止，避免伏案办公被判睡岗
        self._sleep_wrists: tuple[float, float] | None = None
        self._sleep_wrists_ts = 0.0
        self.state = "unknown"
        self.alert = ""

    def _reset(self) -> None:
        self._absent_s = 0.0
        self._sleep_s = 0.0
        self._sleep_score = 0.0
        self._last_ts = None
        self._absent_frames = 0
        self._present_frames = 0
        self._awake_frames = 0
        self._sleep_center = None
        self._sleep_still_s = 0.0
        self._sleep_misses = 0
        self._sleep_wrists = None
        self._sleep_wrists_ts = 0.0

    def _in_roi(self, person: dict, width: float, height: float) -> bool:
        """岗位区域判定：人体框与区域有足够重叠，或髋部/框中心落在区域内。

        坐着被桌子挡住时髋部关键点经常缺失，只看髋部会把在岗的人判成离岗，
        因此改成"重叠面积占比 + 中心点"双条件。
        """
        x1, y1, x2, y2 = self.cfg.roi
        # 区域过小视为无效（历史误拖留下的细条），按整幅画面处理，避免一直误报离岗
        if x2 - x1 < 0.12 or y2 - y1 < 0.12:
            return True
        b = person["box"]
        w = max(width, 1)
        h = max(height, 1)
        bx1, bx2 = b[0] / w, b[2] / w
        by1, by2 = b[1] / h, b[3] / h
        iw = max(0.0, min(bx2, x2) - max(bx1, x1))
        ih = max(0.0, min(by2, y2) - max(by1, y1))
        area = max((bx2 - bx1) * (by2 - by1), 1e-6)
        # 仅擦到 ROI 边缘的路人不应占用岗位；真正坐在岗位的人即使被桌子
        # 遮住，也会通过髋部/框中心的锚点判断保留召回。
        if (iw * ih) / area >= 0.40:
            return True
        hip = _mid(person.get("kp") or [], L_HIP, R_HIP)
        if hip is not None:
            cx = hip[0] / w
            cy = hip[1] / h
        else:
            cx = (bx1 + bx2) / 2.0
            cy = (by1 + by2) / 2.0
        return x1 <= cx <= x2 and y1 <= cy <= y2

    def _hands_moving(self, person: dict, width: float, ts: float) -> bool:
        """手腕在明显移动 => 人还清醒（打字、写字、翻页），不累计睡岗静止时长"""
        kp = person.get("kp") or []
        pts = [kp[i] for i in (L_WRI, R_WRI) if len(kp) > i and kp[i][2] >= 0.3]
        if not pts:
            return False
        cur = (
            sum(p[0] for p in pts) / len(pts),
            sum(p[1] for p in pts) / len(pts),
        )
        if self._sleep_wrists is None:
            self._sleep_wrists = cur
            self._sleep_wrists_ts = ts
            return False
        if ts - self._sleep_wrists_ts < 0.25:
            return False
        ox, oy = self._sleep_wrists
        moved = ((cur[0] - ox) ** 2 + (cur[1] - oy) ** 2) ** 0.5
        self._sleep_wrists = cur
        self._sleep_wrists_ts = ts
        return moved > 0.025 * max(width, 1)

    def update(self, ts: float, result: dict | None) -> dict:
        cfg = self.cfg
        # 推理异常、JPEG 解码失败或线程超时都没有可靠的“无人”结论。
        # 保留上一次状态，避免一次模型故障累计成离岗告警。
        if result is None:
            return {
                "state": self.state,
                "alert": "",
                "absent_seconds": round(max(self._absent_s, 0.0), 1),
                "sleep_seconds": round(max(self._sleep_s, 0.0), 1),
                "in_roi": self._present_frames > 0,
                "posture": {},
                "person": None,
                "persons": [],
                "people": 0,
                "width": 1,
                "height": 1,
            }
        width = (result or {}).get("width") or 1
        height = (result or {}).get("height") or 1

        # 两次检测之间的实际间隔；长时间断流时上限截断，避免一次加满
        dt = cfg.interval
        if self._last_ts is not None:
            dt = ts - self._last_ts
        dt = max(0.0, min(dt, 5.0 * max(cfg.interval, 0.1)))
        self._last_ts = ts
        absent_s = 0.0
        sleep_s = 0.0

        # 区域内所有人一起判定：不再只看面积最大的那个人，
        # 多人画面里远端/角落的人趴桌也能被判出来
        persons = (result or {}).get("persons") or []
        if not persons and (result or {}).get("person"):
            persons = [result["person"]]
        for p in persons:
            p["in_roi"] = False
            p["sleeping"] = False
        in_roi = [p for p in persons if self._in_roi(p, width, height)]
        for p in in_roi:
            p["in_roi"] = True
        person = None
        if in_roi:
            person = max(
                in_roi,
                key=lambda p: (p["box"][2] - p["box"][0]) * (p["box"][3] - p["box"][1]),
            )

        present_confirm_frames = max(
            2,
            int(ceil(cfg.presence_confirm_seconds / max(cfg.interval, 0.05))),
        )
        sleep_miss_limit = max(
            3,
            int(ceil(0.8 / max(cfg.interval, 0.05))),
        )
        if person is None:
            self._present_frames = 0
            self._absent_frames += 1
            # 推理线程偶发超时/遮挡会造成零散空帧。只有连续空帧达到确认窗口
            # 才累计离岗时间，避免 30 秒内的间歇漏检误报离岗。
            confirm_frames = max(
                2,
                int(ceil(cfg.absence_confirm_seconds / max(cfg.interval, 0.05))),
            )
            if self._absent_frames >= confirm_frames:
                self._absent_s += dt
            else:
                self._absent_s = max(0.0, self._absent_s - dt)
            self._sleep_misses += 1
            # 姿态目标允许短暂漏检，避免一个遮挡/压缩坏帧把睡岗累计清零。
            if self._absent_frames >= sleep_miss_limit:
                self._sleep_s = 0.0
                self._sleep_score = 0.0
                self._sleep_center = None
                self._sleep_still_s = 0.0
                self._sleep_wrists = None
                self._sleep_wrists_ts = 0.0
                self._awake_frames = 0
            absent_s = self._absent_s
            # 只有「连续无人」达到阈值才判离岗：单帧漏检或有人路过不会把画面标红
            if absent_s >= cfg.leave_seconds:
                self.state = "absent"
                self.alert = "leave"
            elif self.state == "sleeping" and self._sleep_misses < sleep_miss_limit:
                # 短暂遮挡/坏帧不应让已经确认的睡岗在前端闪回在岗。
                self.alert = "sleep"
            else:
                self.state = "present"
                self.alert = ""
            sleep_s = self._sleep_s
            posture = {}
        else:
            self._absent_frames = 0
            self._present_frames += 1
            # 只有连续有人达到确认窗口才清空离岗计时。单帧/短暂路人不能
            # 把已经累计的离岗时间清零，降低离岗漏报。
            if self._present_frames >= present_confirm_frames:
                self._absent_s = 0.0
            else:
                self._absent_s = max(0.0, self._absent_s - 0.25 * dt)
            absent_s = self._absent_s

            # 区域内所有够大、没被画面截断的人逐一做姿态判定
            cand = None
            cand_d = None
            cand_posture = None
            for p in in_roi:
                b = p["box"]
                bh = max(b[3] - b[1], 1.0)
                clipped = b[0] <= 2 or b[1] <= 2 or b[2] >= width - 2 or b[3] >= height - 2
                if bh < 0.12 * height or clipped:
                    continue
                post = analyze_posture(p, cfg)
                p["posture"] = post
                # 红框只给「姿态持续成立」的那个人，单帧姿态不直接标红，避免闪框
                p["sleeping"] = False
                if not post["sleeping"]:
                    continue
                cx = (b[0] + b[2]) / 2.0
                cy = (b[1] + b[3]) / 2.0
                d = None
                if self._sleep_center is not None:
                    d = ((cx - self._sleep_center[0]) ** 2 + (cy - self._sleep_center[1]) ** 2) ** 0.5
                    # 离上一帧的睡岗目标太远，按另一个人处理，不混算时长
                    if d > 0.15 * width:
                        continue
                if cand is None or (d is not None and cand_d is not None and d < cand_d):
                    cand, cand_d, cand_posture = p, d, post

            if cand is not None:
                b = cand["box"]
                cx = (b[0] + b[2]) / 2.0
                cy = (b[1] + b[3]) / 2.0
                if self._sleep_center is None:
                    self._sleep_center = (cx, cy)
                    self._sleep_still_s = 0.0
                else:
                    ox, oy = self._sleep_center
                    moved = ((cx - ox) ** 2 + (cy - oy) ** 2) ** 0.5
                    # 手在动（写字/打字/翻页）说明人没睡，静止时长清零
                    hands = self._hands_moving(cand, width, ts)
                    if moved <= 0.02 * width and not hands:
                        self._sleep_still_s += dt
                    else:
                        self._sleep_still_s = 0.0
                    # 质心缓慢跟随：容忍轻微挪动，又不会从一个人漂到另一个人
                    self._sleep_center = (0.5 * ox + 0.5 * cx, 0.5 * oy + 0.5 * cy)
                self._sleep_misses = 0
                stable = self._sleep_still_s >= cfg.still_seconds
            else:
                self._sleep_misses += 1
                if self._sleep_misses >= sleep_miss_limit:
                    self._sleep_center = None
                    self._sleep_still_s = 0.0
                    self._sleep_wrists = None
                    self._sleep_wrists_ts = 0.0
                # 姿态模型偶发漏出关键点时沿用已确认的睡岗置信度；连续
                # 超过容忍窗口才清除，避免漏检导致告警丢失。
                stable = self._sleep_score >= 0.55 and self._sleep_misses < sleep_miss_limit

            # 单帧姿态抖动不可靠：指数平滑 + 静止时长，减少误报
            self._sleep_score = 0.65 * self._sleep_score + 0.35 * (1.0 if stable else 0.0)
            # 姿态稳定成立后才给红框：连续几帧都像睡着才标红，避免单帧误检闪框
            if cand is not None and self._sleep_score >= 0.55:
                cand["sleeping"] = True
            if self._sleep_score >= 0.55:
                self._sleep_s += dt
                self._awake_frames = 0
            else:
                self._sleep_s = max(0.0, self._sleep_s - 2.0 * dt)
                self._awake_frames += 1
                if self._awake_frames >= 3:
                    self._sleep_s = 0.0
            sleep_s = self._sleep_s

            # 姿态恢复就立即退出睡岗，红框不再残留（此前要等约 20 秒衰减完）
            if sleep_s >= cfg.sleep_seconds and self._sleep_score >= 0.45:
                self.state = "sleeping"
                self.alert = "sleep"
            else:
                self.state = "present"
                self.alert = ""
            posture = cand_posture or (person.get("posture") or {})

            # 离岗已经成立时，短暂路人不能立刻把状态改回在岗；只有连续
            # 在岗位区域内达到 presence_confirm_seconds 才恢复正常。
            if self._present_frames < present_confirm_frames and absent_s >= cfg.leave_seconds:
                self.state = "absent"
                self.alert = "leave"

        # 每 60 秒对持续存在的告警再触发一次，交由 AlertManager 冷却决定是否推送
        emitted = ""
        if self.alert:
            last = self._last_alert.get(self.alert)
            if last is None or ts - last >= 60.0:
                self._last_alert[self.alert] = ts
                emitted = self.alert

        return {
            "state": self.state,
            "alert": emitted,
            "absent_seconds": round(max(absent_s, 0.0), 1),
            "sleep_seconds": round(max(sleep_s, 0.0), 1),
            "in_roi": bool(person),
            "posture": posture,
            "person": person,
            "persons": persons,
            "people": (result or {}).get("people", 0),
            "width": width,
            "height": height,
        }


class SeatState:
    """单个座位（岗位）的在岗 / 离岗 / 睡岗状态机"""

    def __init__(self, cfg: DetectionConfig, seat_id: int) -> None:
        self.cfg = cfg
        self.id = seat_id
        self.absent_s = 0.0
        self.sleep_s = 0.0
        self.sleep_score = 0.0
        self.present_frames = 0
        self.absent_frames = 0
        self.awake_frames = 0
        self.sleep_misses = 0
        self.still_s = 0.0
        self.last_center: tuple[float, float] | None = None
        self._wrists: tuple[float, float] | None = None
        self._wrists_ts = 0.0
        self._emitted = ""
        self.state = "present"
        self.alert = ""
        self.person: dict | None = None

    def update(
        self,
        ts: float,
        dt: float,
        person: dict | None,
        width: float,
        height: float,
    ) -> str:
        cfg = self.cfg
        self.person = person
        if person is None:
            self.present_frames = 0
            self.absent_frames += 1
            confirm_frames = max(
                2,
                int(ceil(cfg.absence_confirm_seconds / max(cfg.interval, 0.05))),
            )
            if self.absent_frames >= confirm_frames:
                self.absent_s += dt
            else:
                self.absent_s = max(0.0, self.absent_s - dt)
            self.sleep_misses += 1
            sleep_miss_limit = max(3, int(ceil(0.8 / max(cfg.interval, 0.05))))
            if self.sleep_misses >= sleep_miss_limit:
                self.sleep_s = 0.0
                self.sleep_score = 0.0
                self.still_s = 0.0
                self.last_center = None
                self.awake_frames = 0
                self._wrists = None
                self._wrists_ts = 0.0
            if self.absent_s >= cfg.leave_seconds:
                self.state = "absent"
                self.alert = "leave"
            elif self.state == "sleeping" and self.sleep_misses < sleep_miss_limit:
                self.alert = "sleep"
            else:
                self.state = "present"
                self.alert = ""
            return self._emit()

        self.absent_frames = 0
        self.sleep_misses = 0
        self.present_frames += 1
        # 连续有人达到确认窗口才清空离岗计时，避免路过者造成离岗漏报。
        present_confirm_frames = max(
            2,
            int(ceil(cfg.presence_confirm_seconds / max(cfg.interval, 0.05))),
        )
        if self.present_frames >= present_confirm_frames:
            self.absent_s = 0.0
        else:
            self.absent_s = max(0.0, self.absent_s - 0.25 * dt)

        b = person["box"]
        center = ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)
        if self.last_center is not None:
            dx = center[0] - self.last_center[0]
            dy = center[1] - self.last_center[1]
            if (dx * dx + dy * dy) ** 0.5 <= 0.02 * width:
                self.still_s += dt
            else:
                self.still_s = 0.0
        self.last_center = center

        bh = max(b[3] - b[1], 1.0)
        clipped = b[0] <= 2 or b[1] <= 2 or b[2] >= width - 2 or b[3] >= height - 2
        posture = {"sleeping": False}
        if bh >= 0.08 * height and not clipped:
            posture = analyze_posture(person, cfg)

        hands_moving = self._hands_moving(person, width, ts)
        sleep_like = (
            bool(posture["sleeping"])
            and self.still_s >= cfg.still_seconds
            and not hands_moving
        )
        self.sleep_score = 0.65 * self.sleep_score + 0.35 * (1.0 if sleep_like else 0.0)
        if self.sleep_score >= 0.55:
            self.sleep_s += dt
            self.awake_frames = 0
        else:
            self.sleep_s = max(0.0, self.sleep_s - 2.0 * dt)
            self.awake_frames += 1
            if self.awake_frames >= 3:
                self.sleep_s = 0.0

        if self.sleep_s >= cfg.sleep_seconds and self.sleep_score >= 0.45:
            self.state = "sleeping"
            self.alert = "sleep"
        else:
            self.state = "present"
            self.alert = ""
        if self.present_frames < present_confirm_frames and self.absent_s >= cfg.leave_seconds:
            self.state = "absent"
            self.alert = "leave"
        return self._emit()

    def _hands_moving(self, person: dict, width: float, ts: float) -> bool:
        """手腕有明显位移时视为清醒，避免打字/写字被判成睡岗。"""
        kp = person.get("kp") or []
        pts = [kp[i] for i in (L_WRI, R_WRI) if len(kp) > i and kp[i][2] >= 0.3]
        if not pts:
            return False
        cur = (
            sum(p[0] for p in pts) / len(pts),
            sum(p[1] for p in pts) / len(pts),
        )
        if self._wrists is None:
            self._wrists = cur
            self._wrists_ts = ts
            return False
        if ts - self._wrists_ts < 0.25:
            return False
        old = self._wrists
        self._wrists = cur
        self._wrists_ts = ts
        return ((cur[0] - old[0]) ** 2 + (cur[1] - old[1]) ** 2) ** 0.5 > 0.025 * max(width, 1)

    def _emit(self) -> str:
        # 只在状态切换时告警一次，长期离岗/睡岗不会每 60 秒重复刷记录
        emitted = self.alert if (self.alert and self.alert != self._emitted) else ""
        self._emitted = self.alert
        return emitted


class CameraAI:
    """串起 CameraStream 与检测：抽帧 -> 推理 -> 状态机 -> 广播/告警"""

    def __init__(
        self,
        camera,
        cfg: DetectionConfig,
        detector: PoseDetector,
        on_alert,
        chair: WorkstationDetector | None = None,
        person: PersonDetector | None = None,
        reid=None,
    ) -> None:
        self.camera = camera
        self.cfg = cfg
        self.detector = detector
        self.on_alert = on_alert
        self.chair = chair
        self.person = person
        self.reid = reid
        self._closing = False
        # 人体检测（互补召回）的最近结果，在后续几帧里复用，避免每秒跳一次
        self._extra: list[list[float]] = []
        self._extra_at = 0.0
        self._last_person_at = 0.0
        self.monitor = SeatMonitor(cfg)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._busy = False
        self._last_at = 0.0
        self._disabled_reported = False
        # 轻量轨迹：跨帧给同一个人分配固定 track id，前端据此做插值
        self._tracks: dict[int, dict] = {}
        self._next_tid = 1
        # 自动发现的电脑工位（座位=岗位）：显示器/笔记本框为归一化坐标
        self._seats: list[dict] = []
        self._seat_states: dict[int, SeatState] = {}
        self._next_seat = 1
        self._last_seats_at = 0.0
        self._last_apply_ts = 0.0
        self._duty_state = "unknown"
        self._workstations_changed_at = 0.0
        self.set_workstations(cfg.workstations)

    def set_workstations(self, boxes: list[list[float]]) -> None:
        """固定岗位区域各自计时，不依赖临时检测到显示器。"""
        rules = self.cfg.workstation_rules or legacy_posts(boxes)
        self._seats = [{"id": rule['id'], "name":rule['name'], "box": list(rule['box']), "miss": 0,
                        "active": not self.cfg.workstations_require_presence, "manual": True,
                        "rule":rule, "duty_session":None} for rule in rules]
        self._seat_states = {seat['id']: SeatState(self.cfg,seat['id']) for seat in self._seats}
        self._next_seat = max((s['id'] for s in self._seats),default=0)+1

    def apply_workstation_config(self, rules):
        old_seats={s['id']:s for s in self._seats}
        old_states=self._seat_states.copy()
        self.cfg.workstation_rules=rules
        self.cfg.workstations=[p['box'] for p in rules]
        self.cfg.workstations_configured=True
        self.monitor=SeatMonitor(self.cfg)
        self.set_workstations(self.cfg.workstations)
        for index,seat in enumerate(self._seats):
            previous=old_seats.get(seat['id'])
            if previous and previous.get('rule')==seat['rule']:
                self._seats[index]=previous
                self._seat_states[seat['id']]=old_states[seat['id']]
        self._duty_state='unknown'
        self._workstations_changed_at=time.time()

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled and self.detector.ready

    def offer(self, jpeg: bytes) -> None:
        """由 CameraStream 在事件循环线程里调用，必须立即返回"""
        if self._closing or not self.cfg.enabled:
            return
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        if self.detector.error:
            # 模型不可用只通知前端一次（例如没装 torch / 模型下载失败）
            if not self._disabled_reported:
                self._disabled_reported = True
                self.camera.broadcast_json(
                    {
                        "type": "detect",
                        "camera_id": self.camera.id,
                        "enabled": False,
                        "error": self.detector.error,
                        "roi": list(self.cfg.roi),
                    }
                )
            return
        if self._busy:
            return
        now = time.time()
        if now - self._last_at < self.cfg.interval:
            return
        self._last_at = now
        self._busy = True
        # 椅子识别低频运行：座位基本不动，没必要每帧都跑检测模型
        need_chairs = (
            self.chair is not None
            and self.cfg.seats_enabled
            and not (self.cfg.workstations or self.cfg.workstations_configured)
            and not self.chair.error
            and now - self._last_seats_at >= self.cfg.seat_refresh
        )
        if need_chairs:
            self._last_seats_at = now
        # 人体检测低频运行：姿态模型每帧都跑，这里只负责补漏，1 秒一次足够
        need_person = (
            self.person is not None
            and self.cfg.person_enabled
            and not self.person.error
            and now - self._last_person_at >= self.cfg.person_refresh
        )
        if need_person:
            self._last_person_at = now
        _EXECUTOR.submit(self._work, jpeg, now, need_chairs, need_person)

    def _assign_tracks(self, result: dict | None, now: float) -> None:
        """全局一对一空间匹配，保留短时遮挡轨迹；过期轨迹不参与关联。"""
        from scipy.optimize import linear_sum_assignment
        import numpy as np

        persons = (result or {}).get("persons") or []
        self._tracks = {tid: tr for tid, tr in self._tracks.items() if now-tr["ts"] <= 4.0}
        olds = list(self._tracks.items())
        assignments = {}
        if persons and olds:
            cost = np.full((len(persons), len(olds)), 100.0)
            for i, person in enumerate(persons):
                box = person["box"]
                cx, cy = (box[0]+box[2])/2, (box[1]+box[3])/2
                for j, (tid, track) in enumerate(olds):
                    gap = max(0.0, now-track["ts"])
                    old = track["box"]
                    velocity = track.get("velocity", [0, 0, 0, 0])
                    predicted = [old[k] + velocity[k]*min(gap, .6) for k in range(4)]
                    overlap = max(_iou(box, old), _iou(box, predicted))
                    ox, oy = (predicted[0]+predicted[2])/2, (predicted[1]+predicted[3])/2
                    scale = max(20, min(box[2]-box[0], old[2]-old[0]))
                    distance = math.hypot(cx-ox, cy-oy)/scale
                    if overlap >= .2 or (gap < 1.2 and distance < .6):
                        cost[i, j] = 1-overlap + min(distance, 2)*.08
            rows, columns = linear_sum_assignment(cost)
            assignments = {int(i): olds[int(j)][0] for i, j in zip(rows, columns) if cost[i,j] < 100}
        for i, person in enumerate(persons):
            box = person["box"]
            tid = assignments.get(i)
            if tid is None:
                tid = self._next_tid
                self._next_tid += 1
                smooth = list(box)
                velocity = [0, 0, 0, 0]
            else:
                old = self._tracks[tid]
                smooth = [.92*box[k]+.08*old["box"][k] for k in range(4)]
                dt = max(.05, now-old["ts"])
                velocity = [.5*old.get("velocity", [0,0,0,0])[k]+.5*(smooth[k]-old["box"][k])/dt for k in range(4)]
            person["track"] = tid
            person["box_smooth"] = smooth
            self._tracks[tid] = {"box": smooth, "ts": now, "velocity": velocity}

    def _work(
        self,
        jpeg: bytes,
        submitted: float,
        need_chairs: bool = False,
        need_person: bool = False,
    ) -> None:
        # 任务在线程池里排队后已经过期时，直接释放 busy 状态并等待下一帧。
        # 继续推理旧画面会让“人已经走了，框还停在原地”持续一秒以上。
        if time.time() - submitted > _MAX_DETECT_AGE:
            if self._loop is not None and not self._loop.is_closed():
                try:
                    self._loop.call_soon_threadsafe(self._drop_stale)
                except RuntimeError:
                    pass
            return
        result = None
        chairs = None
        extra = None
        try:
            result = self.detector.infer(jpeg)
        except Exception as exc:
            log.warning("[%s] 检测失败: %s", self.camera.id, exc)
        if need_chairs and self.chair is not None:
            try:
                chairs = self.chair.detect(jpeg)
            except Exception as exc:
                log.warning("[%s] 工位识别失败: %s", self.camera.id, exc)
        if need_person and self.person is not None:
            try:
                extra = self.person.detect(jpeg)
            except Exception as exc:
                log.warning("[%s] 人体检测失败: %s", self.camera.id, exc)
        if self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(
                    self._apply, jpeg, result, submitted, chairs, extra
                )
            except RuntimeError:
                # 服务正在关闭时事件循环可能已关闭，忽略这次检测结果即可
                pass

    def _drop_stale(self) -> None:
        """丢弃在线程池中排队过久的检测任务，允许最新帧进入。"""
        self._busy = False

    def _merge_extra(self, result: dict | None, extra: dict | None, now: float) -> None:
        """把人体检测的结果并进姿态检测结果：只保留姿态模型没检到的人。"""
        if extra is not None:
            self._extra = extra.get("boxes") or []
            self._extra_at = now
        if result is None or not self._extra:
            return
        if now - self._extra_at > self.cfg.person_hold:
            return
        persons = result.get("persons") or []
        for b in self._extra:
            box = [float(v) for v in b[:4]]
            # 和姿态框重叠（或中心/尺寸几乎一致）的是同一个人，跳过，避免重复画框
            if any(_same_person(box, p["box"]) for p in persons):
                continue
            persons.append({"box": box, "kp": [], "score": float(b[4])})
        result["persons"] = persons
        result["people"] = len(persons)

    def _update_seats(self, chairs: dict | None, now: float) -> None:
        """把新识别到的电脑/显示器合并进工位列表，并给每个工位建独立状态机"""
        boxes = (chairs or {}).get("boxes") or []
        matched: set[int] = set()
        for box in boxes:
            cx = (box[0] + box[2]) / 2.0
            cy = (box[1] + box[3]) / 2.0
            best = None
            best_iou = 0.0
            for s in self._seats:
                if s["id"] in matched:
                    continue
                iou = _iou(box, s["box"])
                if iou > best_iou:
                    best, best_iou = s, iou
            if best is not None and best_iou >= 0.4:
                best["box"] = [0.8 * best["box"][i] + 0.2 * box[i] for i in range(4)]
                best["miss"] = 0
                matched.add(best["id"])
                continue
            # 同一张桌子上可能同时有显示器和笔记本，只保留一个工位
            near = None
            for s in self._seats:
                if s["id"] in matched:
                    continue
                sx = (s["box"][0] + s["box"][2]) / 2.0
                sy = (s["box"][1] + s["box"][3]) / 2.0
                if abs(cx - sx) < 0.05 and abs(cy - sy) < 0.08:
                    near = s
                    break
            if near is not None:
                near["miss"] = 0
                matched.add(near["id"])
                continue
            sid = self._next_seat
            self._next_seat += 1
            self._seats.append({"id": sid, "box": list(box), "miss": 0, "active": False})
            self._seat_states[sid] = SeatState(self.cfg, sid)
            matched.add(sid)
        removed = []
        for s in self._seats:
            if s["id"] not in matched:
                s["miss"] += 1
                if s["miss"] > 3:  # 连续 4 次识别不到才移除，容忍偶发漏检
                    removed.append(s["id"])
        if removed:
            self._seats = [s for s in self._seats if s["id"] not in removed]
            for sid in removed:
                self._seat_states.pop(sid, None)

    def _seat_of(self, person: dict, width: float, height: float, candidates=None) -> dict | None:
        """判断一个人是否坐在某个电脑工位前：座面点落在显示器框上下延伸带内"""
        b = person["box"]
        hip = _mid(person.get("kp") or [], L_HIP, R_HIP)
        if hip is not None:
            nx, ny = hip[0] / max(width, 1), hip[1] / max(height, 1)
        else:
            nx = (b[0] + b[2]) / 2.0 / max(width, 1)
            ny = b[3] / max(height, 1)
        best = None
        best_area = 1e9
        for s in (self._seats if candidates is None else candidates):
            x1, y1, x2, y2 = s["box"]
            if s.get("manual"):
                bx1, by1, bx2, by2 = b[0] / max(width, 1), b[1] / max(height, 1), b[2] / max(width, 1), b[3] / max(height, 1)
                overlap = max(0.0, min(bx2, x2) - max(bx1, x1)) * max(0.0, min(by2, y2) - max(by1, y1))
                area = max((bx2 - bx1) * (by2 - by1), 1e-8)
                if overlap / area >= 0.25:
                    score = -overlap / area
                    if score < best_area:
                        best, best_area = s, score
                continue
            h = max(y2 - y1, 1e-6)
            # 人坐在显示器后面/前面时，髋部或可见框底通常在显示器上下附近
            if ny < y1 - 0.90 * h or ny > y2 + 0.45 * h:
                continue
            mx = 0.35 * (x2 - x1)
            if not (x1 - mx <= nx <= x2 + mx):
                continue
            area = (x2 - x1) * h
            if area < best_area:
                best, best_area = s, area
        return best

    def _apply_seats(
        self,
        now: float,
        dt: float,
        result: dict | None,
        persons: list[dict],
        width: float,
        height: float,
    ) -> dict:
        duties={s['id']:evaluate_duty(s.get('rule') or {},now) for s in self._seats}
        eligible=[s for s in self._seats if duties[s['id']]['allowed']]
        seat_persons: dict[int, dict | None] = {s["id"]: None for s in self._seats}
        for p in persons:
            seat = self._seat_of(p, width, height, eligible)
            if seat is None:
                continue
            cur = seat_persons.get(seat["id"])
            if cur is None or _box_area(p["box"]) > _box_area(cur["box"]):
                seat_persons[seat["id"]] = p

        seat_out = []
        alerts: list[tuple[SeatState, str]] = []
        worst_state = "present"
        worst_seat = None
        worst_abs = 0.0
        worst_sleep = 0.0
        any_occupied = False
        main_person = None
        for s in self._seats:
            duty=duties[s['id']]
            if not duty['allowed']:
                self._seat_states[s['id']]=SeatState(self.cfg,s['id'])
                s['duty_session']=None;s.pop('presence_s',None)
                s['active']=not self.cfg.workstations_require_presence
                seat_out.append({'id':s['id'],'name':s.get('name'), 'box':[round(v,4) for v in s['box']],
                    'active':False,'occupied':False,'state':duty['reason'],'duty_reason':duty['reason'],
                    'absent_seconds':0.0,'sleep_seconds':0.0})
                continue
            if s.get('manual') and s.get('duty_session')!=duty['session']:
                self._seat_states[s['id']]=SeatState(self.cfg,s['id'])
                s['duty_session']=duty['session'];s.pop('presence_s',None)
                s['active']=not self.cfg.workstations_require_presence
            st = self._seat_states.get(s["id"])
            if st is None:
                continue
            p = seat_persons.get(s["id"])
            if s.get("manual") and not s["active"]:
                elapsed = s.get("presence_s", 0.0) + min(dt, 0.5) if p else 0.0
                s["presence_s"] = elapsed
                s["active"] = elapsed >= max(0.5, self.cfg.presence_confirm_seconds)
            elif p is not None:
                s["active"] = True
            if not s.get("active"):
                # 从未有人坐过的椅子不算岗位，不参与离岗/睡岗判定，也不刷计时
                seat_out.append(
                    {
                        "id": s["id"], "name":s.get("name"), "duty_reason":"active",
                        "box": [round(v, 4) for v in s["box"]],
                        "active": False,
                        "occupied": False,
                        "state": "empty",
                        "absent_seconds": 0.0,
                        "sleep_seconds": 0.0,
                    }
                )
                continue
            emitted = st.update(now, dt, p, width, height)
            if p is not None:
                any_occupied = True
                p["in_roi"] = True
                p["seat"] = s["id"]
                p["sleeping"] = st.state == "sleeping"
            if s.get("active") and emitted:
                alerts.append((st, emitted))
            seat_out.append(
                {
                    "id": s["id"], "name":s.get("name"), "duty_reason":"active",
                    "box": [round(v, 4) for v in s["box"]],
                    "active": bool(s.get("active")),
                    "occupied": p is not None,
                    "state": st.state,
                    "absent_seconds": round(st.absent_s, 1),
                    "sleep_seconds": round(st.sleep_s, 1),
                }
            )
            if st.state == "sleeping":
                if worst_state != "sleeping" or st.sleep_s > worst_sleep:
                    worst_state = "sleeping"
                    worst_seat = s["id"]
                    worst_sleep = st.sleep_s
                    main_person = p
            elif st.state == "absent" and worst_state != "sleeping":
                if worst_state != "absent" or st.absent_s > worst_abs:
                    worst_state = "absent"
                    worst_seat = s["id"]
                    worst_abs = st.absent_s
                    main_person = None
            elif worst_state == "present" and p is not None and main_person is None:
                main_person = p

        emitted_kind = ""
        seat_label = None
        for st, kind in alerts:
            if kind:
                emitted_kind = kind
                seat_label = st.id
                if kind == "sleep":
                    main_person = st.person
                break
        # 同一帧多个岗位触发时，本次只下发第一条；其余岗位保留待发送状态，
        # 下一次检测继续发送，避免被状态机提前标记为已告警。
        for st, _ in alerts[1:]:
            st._emitted = ""

        return {
            "state": worst_state if any(s["active"] for s in seat_out) else "off_duty" if not eligible and (self._seats or self.cfg.workstations_configured) else "unknown",
            "alert": emitted_kind,
            "absent_seconds": round(worst_abs, 1),
            "sleep_seconds": round(worst_sleep, 1),
            "in_roi": any_occupied,
            "posture": {},
            "person": main_person,
            "persons": persons,
            "people": (result or {}).get("people", 0),
            "width": width,
            "height": height,
            "seats": seat_out,
            "seat": seat_label,
            "state_seat": worst_seat,
        }

    def _apply(
        self,
        jpeg: bytes,
        result: dict | None,
        submitted: float,
        chairs: dict | None = None,
        extra: dict | None = None,
    ) -> None:
        self._busy = False
        if self._closing or submitted < self._workstations_changed_at:
            return
        # 本次推理失败时不发布空检测结果，避免前端框体闪退，也避免状态机把
        # 失败帧误当成“无人”。下一张有效检测帧会继续更新状态。
        if result is None and extra is None:
            return
        # 排队太久的帧已经和当前画面对不上，画出来就是"人走了框还在原地"
        if time.time() - submitted > _MAX_DETECT_AGE:
            return
        now = time.time()
        configuration_changed = self._workstations_changed_at > self._last_apply_ts
        gap = now - self._last_apply_ts if self._last_apply_ts else 0.0
        if gap > 3.0:
            # A disconnected camera provides no evidence of continuous absence.
            self.monitor = SeatMonitor(self.cfg)
            self._seat_states = {s["id"]: SeatState(self.cfg, s["id"]) for s in self._seats}
            for seat in self._seats:
                seat.pop("presence_s", None)
        dt = min(gap, 2.0) if 0 < gap <= 3.0 else self.cfg.interval
        self._last_apply_ts = now
        try:
            if chairs is not None and not (self.cfg.workstations or self.cfg.workstations_configured):
                self._update_seats(chairs, now)
            # 姿态模型可能整帧漏检，但通用 person 模型仍然找到了人。
            # 之前 result=None 时 _merge_extra 直接返回，补充框因此完全丢失。
            if result is None and extra is not None:
                result = {
                    "person": None,
                    "persons": [],
                    "people": 0,
                    "width": extra.get("width") or 1,
                    "height": extra.get("height") or 1,
                }
            self._merge_extra(result, extra, now)
            self._assign_tracks(result, now)
            persons = (result or {}).get("persons") or []
            if not persons and (result or {}).get("person"):
                persons = [result["person"]]
            for p in persons:
                p["sleeping"] = False
                p["in_roi"] = False
            if self.reid is not None:
                self.reid.update(self.camera.id, jpeg, persons, submitted)
            if self._seats or self.cfg.workstations_configured:
                out = self._apply_seats(
                    now,
                    dt,
                    result,
                    persons,
                    (result or {}).get("width") or 1,
                    (result or {}).get("height") or 1,
                )
            else:
                out = self.monitor.update(now, result)
        except Exception as exc:
            log.warning("[%s] 状态机异常: %s", self.camera.id, exc)
            return
        self._duty_state = out["state"]

        payload = {
            "type": "detect",
            "camera_id": self.camera.id,
            "enabled": True,
            "state": out["state"],
            "alert": out["alert"],
            "absent_seconds": out["absent_seconds"],
            "sleep_seconds": out["sleep_seconds"],
            "in_roi": out["in_roi"],
            "roi": list(self.cfg.roi),
            "person": out["person"],
            "persons": (out.get("persons") or [])[:40],
            "people": out["people"],
            "width": out["width"],
            "height": out["height"],
            "posture": out["posture"],
            "leave_seconds": self.cfg.leave_seconds,
            "sleep_threshold": self.cfg.sleep_seconds,
            "seats": out.get("seats") or [],
            "workstations_configured": bool(self.cfg.workstations or self.cfg.workstations_configured),
            "workstation_count": len(self._seats),
            "seat": out.get("seat"),
            "state_seat": out.get("state_seat"),
            # 这帧检测结果相对当前时刻已经旧了多少（推理+排队），前端据此做前向补偿
            "age_ms": round(max(0.0, now - submitted) * 1000, 1),
            # 检测所用的画面在服务端的时刻(ms)，和显示帧的时间戳同源，前端用它把框推到当前画面
            "src_ts": round(submitted * 1000),
        }
        observer = getattr(self, 'on_observation', None)
        if observer:
            rows = out.get('seats') or ([] if self.cfg.workstations_configured else [{
                'id': None, 'state': out['state'], 'absent_seconds': out['absent_seconds'],
                'sleep_seconds': out['sleep_seconds']}])
            observer(self.camera.id, rows, now, gap > 3.0 or configuration_changed)
        self.camera.broadcast_json(payload)

        if out["alert"]:
            kind = out["alert"]
            label = "离岗" if kind == "leave" else "睡岗"
            prefix = f"工位{out['seat']} " if out.get("seat") else ""
            # 给告警标出「谁」：按从左到右编号，睡眠告警把当事人框红
            persons = out.get("persons") or []
            ordered = sorted(persons, key=lambda q: q["box"][0] + q["box"][2])
            target = out.get("person")
            tidx = None
            for i, q in enumerate(ordered, 1):
                if q is target:
                    tidx = i
                    break
            if kind == "sleep" and target is not None and tidx:
                cx = (target["box"][0] + target["box"][2]) / 2.0
                zone = "左侧" if cx < 0.33 else ("右侧" if cx > 0.66 else "中间")
                who = f"{zone}第{tidx}人"
            elif kind == "leave":
                who = "岗位区域无人"
            else:
                who = ""
            marks = [
                {"box": q["box"], "label": i, "target": q is target}
                for i, q in enumerate(ordered, 1)
            ]
            seconds = out["absent_seconds"] if kind == "leave" else out["sleep_seconds"]
            seat = next((s for s in out.get("seats", []) if s["id"] == out.get("seat")), None)
            if seat:
                seconds = seat["absent_seconds" if kind == "leave" else "sleep_seconds"]
            message = (
                f"{self.camera.name} {prefix}{who} {label}（{seconds} 秒）"
                if who
                else f"{self.camera.name} {prefix}检测到{label}（{seconds} 秒）"
            )
            try:
                self.on_alert(
                    self.camera,
                    kind,
                    message,
                    jpeg,
                    {
                        "marks": marks,
                        "roi": seat["box"] if seat else list(self.cfg.roi),
                        "workstation_id": out.get("seat"),
                        "workstation_name": seat.get("name") if seat else None,
                        "duration_seconds": seconds,
                        "threshold_seconds": self.cfg.leave_seconds if kind == "leave" else self.cfg.sleep_seconds,
                    },
                )
            except Exception as exc:
                log.warning("[%s] 告警处理失败: %s", self.camera.id, exc)

    def status(self) -> dict:
        return {
            "enabled": bool(self.cfg.enabled),
            "ready": self.detector.ready,
            "error": self.detector.error,
            "state": (self._duty_state if self._last_apply_ts and
                      time.time() - self._last_apply_ts < 3 else "unknown") if self.enabled else "disabled",
            "roi": list(self.cfg.roi),
            "leave_seconds": self.cfg.leave_seconds,
            "sleep_seconds": self.cfg.sleep_seconds,
            "interval": self.cfg.interval,
            "seats": len(self._seats),
            "seat_active": sum(1 for s in self._seats if s.get("active")),
            "workstations_require_presence": self.cfg.workstations_require_presence,
            "last_result_age_ms": round(max(0, time.time() - self._last_apply_ts) * 1000)
                if self._last_apply_ts else None,
            "seat_error": self.chair.error if self.chair else "",
            "person_error": self.person.error if self.person else "",
        }
