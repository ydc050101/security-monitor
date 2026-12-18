"""Human annotations bound to immutable event evidence; no training is started here."""
import asyncio
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import zipfile
from functools import lru_cache

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

try:
    from .evidence import media_presence
except ImportError:
    from evidence import media_presence

LABELS = {'normal_work', 'suspected_sleep', 'post_empty', 'uncertain'}
BOX_LABELS = {'normal_work', 'suspected_sleep', 'uncertain'}


class AnnotationError(ValueError):
    pass


class Conflict(AnnotationError):
    pass


class MissingEvidence(AnnotationError):
    pass


class MissingSample(AnnotationError):
    pass


def finite(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def dimensions(data):
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as image:
            w, h = image.size
            if w < 1 or h < 1 or w > 8192 or h > 8192 or w * h > 25_000_000:
                raise AnnotationError('图像尺寸超出标注范围')
            image.verify()
            return w, h
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise MissingEvidence('图片无法解码') from None


@lru_cache(maxsize=128)
def _file_digest(name, inode, size, modified):
    digest = hashlib.sha256()
    with open(name, 'rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def file_digest(path):
    stat = path.stat()
    return _file_digest(str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns)


def video_duration(path):
    try:
        result = subprocess.run([os.environ.get('FFPROBE_BIN', 'ffprobe'), '-v', 'error',
            '-show_entries', 'format=duration', '-of', 'json', str(path)],
            capture_output=True, timeout=10, check=False)
        duration = float(json.loads(result.stdout)['format']['duration'])
        return duration if result.returncode == 0 and finite(duration, .001, 3600) else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


def validate_document(data, image, duration):
    if not isinstance(data, dict) or set(data) - {
        'revision', 'status', 'source', 'at', 'evidence_sha256', 'image_sha256',
        'scene_label', 'empty_scene', 'boxes', 'interval', 'note'}:
        raise AnnotationError('标注字段无效')
    if type(data.get('revision')) is not int or data['revision'] < 0:
        raise AnnotationError('需要有效的标注版本')
    if data.get('status') not in ('draft', 'annotated', 'excluded'):
        raise AnnotationError('保存状态无效')
    if not isinstance(data.get('scene_label'), str) or data['scene_label'] not in LABELS:
        raise AnnotationError('请选择场景标签')
    if type(data.get('empty_scene')) is not bool:
        raise AnnotationError('需要确认画面是否无人')
    if not isinstance(data.get('note', ''), str) or len(data.get('note', '')) > 1000:
        raise AnnotationError('备注不能超过 1000 字')
    boxes = data.get('boxes')
    if not isinstance(boxes, list) or len(boxes) > 100:
        raise AnnotationError('最多标注 100 个人员框')
    cleaned = []
    for box in boxes:
        if not isinstance(box, dict) or set(box) != {'box', 'behavior'}:
            raise AnnotationError('人员框字段无效')
        coords = box['box']
        if (not isinstance(coords, list) or len(coords) != 4
                or not all(finite(v, 0, 1) for v in coords)
                or coords[0] >= coords[2] or coords[1] >= coords[3]):
            raise AnnotationError('人员框必须是有效的归一化坐标 x1,y1,x2,y2')
        if not isinstance(box['behavior'], str) or box['behavior'] not in BOX_LABELS:
            raise AnnotationError('人员行为标签无效')
        cleaned.append({'box': coords, 'behavior': box['behavior']})
    if boxes and data['empty_scene']:
        raise AnnotationError('标有人体框时不能选择整幅画面无人')
    if data['empty_scene'] and data['scene_label'] != 'post_empty':
        raise AnnotationError('整幅画面无人时，场景应标为岗位无人')
    if data['status'] == 'annotated':
        if data['scene_label'] == 'uncertain':
            raise AnnotationError('无法判断的样本请保存草稿或排除')
        if not boxes and not data['empty_scene']:
            raise AnnotationError('请画出可见人员；整幅画面确实无人时显式勾选无人')
    if data['status'] == 'excluded' and not data.get('note', '').strip():
        raise AnnotationError('排除样本请填写原因')
    interval = data.get('interval')
    if interval is not None:
        if (data['source'] != 'video_frame' or not duration or not isinstance(interval, dict)
                or set(interval) != {'start', 'end'}
                or not finite(interval['start'], 0, duration)
                or not finite(interval['end'], 0, duration)
                or interval['start'] >= interval['end']):
            raise AnnotationError('行为区间必须位于当前录像内，开始早于结束')
    return {'source': data['source'], 'at': image['at'], 'scene_label': data['scene_label'],
            'empty_scene': data['empty_scene'], 'boxes': cleaned, 'interval': interval,
            'note': data.get('note', '').strip(), 'width': image['width'], 'height': image['height'],
            'evidence_sha256': image['evidence_sha256'], 'image_sha256': image['image_sha256']}


class AnnotationService:
    def __init__(self, store, directory):
        self.store, self.directory = store, Path(directory)

    def sample(self, request_id, db=None):
        if not re.fullmatch(r'train-[0-9a-f]{12}', request_id):
            raise MissingSample('样本不存在')
        if db is None:
            with self.store.connection() as connection:
                return self.sample(request_id, connection)
        row = db.execute('SELECT * FROM retraining_requests WHERE id=?', (request_id,)).fetchone()
        if row is None:
            raise MissingSample('样本不存在')
        event = self.store.decode(db.execute('SELECT * FROM events WHERE id=?', (row['event_id'],)).fetchone())
        if event is None:
            raise MissingSample('来源事件不存在')
        return dict(row), event

    def source_path(self, event, source):
        if source not in ('snapshot', 'video_frame'):
            raise AnnotationError('证据来源无效')
        if self.directory.is_symlink():
            raise MissingEvidence('证据目录不可用')
        present = media_presence(event, self.directory)
        key, suffix = ('snapshot', '.jpg') if source == 'snapshot' else ('video', '.mp4')
        if not present[key]:
            raise MissingEvidence('原始证据已缺失或过期，无法标注')
        return self.directory / (event['id'] + suffix)

    def frame(self, request_id, source='snapshot', at=0):
        _, event = self.sample(request_id)
        path = self.source_path(event, source)
        if not finite(at, 0, 3600) or source == 'snapshot' and at != 0:
            raise AnnotationError('取帧时间无效')
        duration = None
        if source == 'snapshot':
            if path.stat().st_size > 32 * 1024 * 1024:
                raise AnnotationError('图片过大')
            data = path.read_bytes()
        else:
            duration = video_duration(path)
            if not duration or at >= duration:
                raise AnnotationError('无法读取录像时长或取帧时间超出范围')
            try:
                result = subprocess.run([os.environ.get('FFMPEG_BIN', 'ffmpeg'), '-v', 'error',
                    '-nostdin', '-threads', '1', '-i', str(path), '-ss', f'{at:.3f}',
                    '-frames:v', '1', '-threads', '1', '-f', 'image2pipe', '-vcodec', 'mjpeg', '-q:v', '2', '-'],
                    capture_output=True, timeout=15, check=False)
                data = result.stdout
                if result.returncode != 0 or not data or len(data) > 32 * 1024 * 1024:
                    raise MissingEvidence('当前录像帧无法解码')
            except (OSError, subprocess.TimeoutExpired):
                raise MissingEvidence('录像取帧失败，请检查 FFmpeg') from None
        w, h = dimensions(data)
        return {'bytes': data, 'width': w, 'height': h, 'at': round(at, 3), 'duration': duration,
                'evidence_sha256': file_digest(path), 'image_sha256': hashlib.sha256(data).hexdigest()}

    def detail(self, request_id):
        request, event = self.sample(request_id)
        present = media_presence(event, self.directory)
        with self.store.connection() as db:
            row = db.execute('SELECT revision,status,document,updated_at FROM sample_annotations WHERE request_id=?',
                             (request_id,)).fetchone()
        duration = video_duration(self.directory / (event['id'] + '.mp4')) if present['video'] else None
        return {'request_id': request_id, 'event_id': event['id'], 'camera_id': event['camera_id'],
                'camera_name': event.get('camera_name', event['camera_id']),
                'workstation_id': event.get('workstation_id'), 'roi': (event.get('perception_at_event') or {}).get('roi'),
                'candidate_type': event['kind'], 'review_decision': (event.get('review') or {}).get('decision'),
                'media': {**present, 'video_duration_seconds': duration,
                          'video_url': f"/api/alerts/{event['id']}/video" if present['video'] else None},
                'revision': row['revision'] if row else 0,
                'status': row['status'] if row else request['status'],
                'annotation': json.loads(row['document']) if row else None,
                'updated_at': row['updated_at'] if row else None}

    def save(self, request_id, data, operator):
        if not isinstance(data, dict):
            raise AnnotationError('标注格式无效')
        image = self.frame(request_id, data.get('source'), data.get('at', 0))
        if (data.get('evidence_sha256') != image['evidence_sha256']
                or data.get('image_sha256') != image['image_sha256']):
            raise Conflict('证据内容已变化，请重新载入后标注')
        document = validate_document(data, image, image['duration'])
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            request, event = self.sample(request_id, db)
            if (event['workflow'] not in ('review_queued', 'reviewed')
                    or (event.get('review') or {}).get('decision') not in ('confirmed', 'dismissed')):
                raise Conflict('来源事件尚未完成有效人工复核')
            self.source_path(event, document['source'])
            existing = db.execute('SELECT revision FROM sample_annotations WHERE request_id=?', (request_id,)).fetchone()
            revision = existing['revision'] if existing else 0
            if revision != data['revision']:
                raise Conflict('标注已被其他页面修改，请重新载入；当前草稿仍保留')
            revision += 1
            status, now = data['status'], time.time()
            encoded = json.dumps(document, ensure_ascii=False, allow_nan=False)
            db.execute('INSERT INTO sample_annotations VALUES (?,?,?,?,?,?,?) ON CONFLICT(request_id) '
                       'DO UPDATE SET revision=excluded.revision,status=excluded.status,document=excluded.document,'
                       'updated_at=excluded.updated_at,operator=excluded.operator',
                       (request_id, event['id'], revision, status, encoded, now, operator))
            db.execute('INSERT INTO sample_annotation_history VALUES (?,?,?,?,?,?)',
                       (request_id, revision, status, encoded, now, operator))
            db.execute("UPDATE retraining_requests SET status=?, payload=json_set(payload,'$.needs_annotation',json(?)) WHERE id=?",
                       ('pending_annotation' if status == 'draft' else status,
                        'true' if status == 'draft' else 'false', request_id))
        return {'request_id': request_id, 'revision': revision, 'status': status, 'updated_at': now}

    def export(self, format_name='yolo', request_id=None):
        if format_name not in ('yolo', 'coco'):
            raise AnnotationError('导出格式无效')
        with self.store.connection() as db:
            rows = db.execute("SELECT request_id,document,revision FROM sample_annotations WHERE status='annotated' "
                              'AND (? IS NULL OR request_id=?) ORDER BY request_id LIMIT 1001',
                              (request_id, request_id)).fetchall()
        if len(rows) > 1000:
            raise AnnotationError('单次最多导出 1000 个已标注样本，请按事件导出')
        if not rows:
            raise AnnotationError('没有已完成标注的样本，草稿和已排除样本不会导出')
        fd, name = tempfile.mkstemp(prefix='monitor-annotations-', suffix='.zip')
        os.close(fd)
        path = Path(name)
        manifest = {'version': 1, 'format': format_name, 'created_at': time.time(), 'samples': [], 'skipped': [],
                    'split': 'unsplit', 'note': '仅导出人工完成标注且证据校验一致的图像。人员框为 person；行为标签和录像区间保存在 annotations.json。请按日期/录像段独立划分训练验证测试集。'}
        coco = {'images': [], 'annotations': [], 'categories': [{'id': 1, 'name': 'person'}]}
        try:
            with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
                for row in rows:
                    doc = json.loads(row['document'])
                    try:
                        frame = self.frame(row['request_id'], doc['source'], doc['at'])
                        if any(frame[key] != doc[key] for key in ('evidence_sha256', 'image_sha256', 'width', 'height')):
                            raise Conflict('证据内容已变化')
                        _, event = self.sample(row['request_id'])
                    except (AnnotationError, OSError):
                        manifest['skipped'].append({'request_id': row['request_id'], 'reason': 'evidence_missing_changed_or_unreadable'})
                        continue
                    image_id = len(coco['images']) + 1
                    filename = event['id'] + '.jpg'
                    archive.writestr('images/' + filename, frame['bytes'])
                    manifest['samples'].append({'request_id': row['request_id'], 'event_id': event['id'],
                        'camera_id': event['camera_id'], 'workstation_id': event.get('workstation_id'),
                        'event_timestamp': event['ts'], 'revision': row['revision'], 'image': 'images/' + filename,
                        'roi': (event.get('perception_at_event') or {}).get('roi'), **doc})
                    w, h = doc['width'], doc['height']
                    coco['images'].append({'id': image_id, 'file_name': 'images/' + filename,
                                           'width': w, 'height': h, 'scene_label': doc['scene_label']})
                    lines = []
                    for box in doc['boxes']:
                        x1, y1, x2, y2 = box['box']
                        lines.append(f'0 {(x1+x2)/2:.8f} {(y1+y2)/2:.8f} {x2-x1:.8f} {y2-y1:.8f}')
                        coco['annotations'].append({'id': len(coco['annotations']) + 1, 'image_id': image_id,
                            'category_id': 1, 'bbox': [x1*w, y1*h, (x2-x1)*w, (y2-y1)*h],
                            'area': (x2-x1)*w*(y2-y1)*h, 'iscrowd': 0, 'attributes': {'behavior': box['behavior']}})
                    if format_name == 'yolo':
                        archive.writestr('labels/' + event['id'] + '.txt', '\n'.join(lines) + ('\n' if lines else ''))
                if not manifest['samples']:
                    raise MissingEvidence('已标注样本的证据均已缺失或变化，未导出数据集')
                archive.writestr('annotations.json', json.dumps(manifest, ensure_ascii=False, indent=2))
                if format_name == 'coco':
                    archive.writestr('coco.json', json.dumps(coco, ensure_ascii=False, indent=2))
                else:
                    archive.writestr('classes.txt', 'person\n')
                archive.writestr('README.txt', '人工标注图像数据集，尚未划分训练/验证/测试集。\n人员框类别：person；行为与时段见 annotations.json。\n事件截图可能已有告警叠字，优先选用录像帧；本导出不含姿态关键点。\n缺失或变化证据的样本已跳过，详见 skipped。\n')
            return path
        except BaseException:
            path.unlink(missing_ok=True)
            raise


def build_annotation_api(get_store, directory):
    import hmac
    router = APIRouter(prefix='/api/annotations')
    media_gate = asyncio.Semaphore(2)
    export_gate = asyncio.Semaphore(1)

    def service():
        store = get_store()
        if not store:
            raise HTTPException(503, '事件库未启用')
        return AnnotationService(store, directory)

    def authorize(value):
        token = os.environ.get('MONITOR_REVIEW_TOKEN')
        if not token:
            raise HTTPException(503, '标注保存密钥未配置')
        if not hmac.compare_digest(value.encode(), ('Bearer ' + token).encode()):
            raise HTTPException(401, '复核密钥无效')
        return os.environ.get('MONITOR_REVIEW_OPERATOR', '值班员')

    async def invoke(function, *args):
        try:
            return await asyncio.to_thread(function, *args)
        except MissingSample as exc:
            raise HTTPException(404, str(exc))
        except (MissingEvidence, Conflict) as exc:
            raise HTTPException(409, str(exc))
        except AnnotationError as exc:
            raise HTTPException(400, str(exc))
        except (OSError, sqlite3.Error):
            raise HTTPException(503, '标注数据或证据暂不可用，请重试')

    @router.get('/export')
    async def export(format: str = Query(default='yolo', pattern='^(yolo|coco)$'),
                     request_id: str | None = None, authorization: str = Header(default='')):
        authorize(authorization)
        async with export_gate:
            path = await invoke(service().export, format, request_id)
        return FileResponse(path, media_type='application/zip', filename=f'annotations-{format}.zip',
                            background=BackgroundTask(path.unlink, missing_ok=True), headers={'Cache-Control': 'no-store'})

    @router.get('/{request_id}')
    async def detail(request_id: str):
        async with media_gate:
            return await invoke(service().detail, request_id)

    @router.get('/{request_id}/frame')
    async def frame(request_id: str, source: str = 'snapshot', at: float = Query(default=0, ge=0, le=3600)):
        async with media_gate:
            image = await invoke(service().frame, request_id, source, at)
        return Response(image['bytes'], media_type='image/jpeg', headers={'Cache-Control': 'no-store',
            'X-Evidence-SHA256': image['evidence_sha256'], 'X-Image-SHA256': image['image_sha256']})

    @router.put('/{request_id}')
    async def save(request_id: str, request: Request, authorization: str = Header(default='')):
        operator = authorize(authorization)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 256 * 1024:
                raise HTTPException(413, '标注内容不能超过 256 KB')
        try:
            data = json.loads(body)
        except ValueError:
            raise HTTPException(400, '标注 JSON 无效')
        async with media_gate:
            return await invoke(service().save, request_id, data, operator)
    return router
