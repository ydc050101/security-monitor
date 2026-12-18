"""异步人体外观 ReID：匿名候选关联、跨镜出现记录和有界本地图库。"""
import json
import logging
import math
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger('reid')
MODEL_NAME = 'person-reidentification-retail-0288'
# A new association strategy must not inherit ambiguous bootstrap descriptors.
# Prior observations remain queryable; identity numbers never get reused.
MODEL_TAG = MODEL_NAME + ':25082c8e783a:gallery-v2'
DEFAULTS = dict(enabled=True, threshold=0.86, margin=0.06, confirmations=3,
                sample_interval=1.0, max_crops=10, gallery_seconds=900,
                min_transition_seconds=2.0, retention_hours=24, overlap_pairs=[])


def load_config(path=None):
    path = Path(path or ROOT / 'config/reid.json')
    settings = {**DEFAULTS, **(json.loads(path.read_text()) if path.exists() else {})}
    if type(settings['enabled']) is not bool:
        raise ValueError('enabled must be a boolean')
    bounds = {'threshold': (.1, .99), 'margin': (0, .5), 'confirmations': (2, 10),
              'sample_interval': (.5, 10), 'max_crops': (1, 40), 'gallery_seconds': (10, 3600),
              'min_transition_seconds': (0, 600), 'retention_hours': (1, 168)}
    for key, (lo, hi) in bounds.items():
        value = settings[key]
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not lo <= value <= hi:
            raise ValueError(f'Invalid ReID setting: {key}')
    for key in ('confirmations', 'max_crops'):
        if type(settings[key]) is not int:
            raise ValueError(f'{key} must be an integer')
    pairs = settings['overlap_pairs']
    if not isinstance(pairs, list) or any(not isinstance(p, list) or len(p) != 2 or any(not isinstance(c, str) for c in p) for p in pairs):
        raise ValueError('Invalid overlap_pairs')
    return settings


def unit(vector):
    vector = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(vector).all() or norm < 1e-8:
        raise ValueError('Invalid appearance embedding')
    return vector / norm


def iou(a, b):
    w = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    h = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = w * h
    return inter / max(1, (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - inter)


class Gallery:
    def __init__(self, path, settings):
        self.path = Path(path)
        self.settings = settings
        self.identities = {}
        self.local = {}
        self.last_cleanup = 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS identities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, model TEXT NOT NULL,
                    first_seen REAL NOT NULL, last_seen REAL NOT NULL, last_camera TEXT NOT NULL,
                    feature BLOB NOT NULL, thumbnail BLOB
                );
                CREATE TABLE IF NOT EXISTS visits (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, identity_id INTEGER NOT NULL,
                    camera_id TEXT NOT NULL, local_track INTEGER NOT NULL,
                    started_at REAL NOT NULL, last_seen REAL NOT NULL,
                    similarity REAL, association TEXT NOT NULL,
                    FOREIGN KEY(identity_id) REFERENCES identities(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS visits_identity ON visits(identity_id, seq);
                CREATE INDEX IF NOT EXISTS identity_seen ON identities(last_seen DESC);
            ''')
            for row in db.execute('SELECT * FROM identities WHERE model=? AND last_seen>? ORDER BY last_seen DESC LIMIT 500',
                                  (MODEL_TAG, time.time()-settings['gallery_seconds'])):
                self.identities[row['id']] = {'feature': np.frombuffer(row['feature'], dtype=np.float32).copy(),
                                             'last_seen': row['last_seen'], 'last_camera': row['last_camera']}

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def public_id(number):
        return f'P-{number:06d}'

    def cleanup(self, now):
        ttl = max(6, self.settings['sample_interval'] * math.ceil(40/self.settings['max_crops']) * 2 + 1)
        self.local = {key: value for key, value in self.local.items() if now-value.get('present_at', value['seen']) < ttl}
        self.identities = {key: value for key, value in self.identities.items()
                           if now-value['last_seen'] <= self.settings['gallery_seconds']}
        if len(self.identities) > 500:
            keep = sorted(self.identities, key=lambda key: self.identities[key]['last_seen'], reverse=True)[:500]
            self.identities = {key: self.identities[key] for key in keep}
        if now-self.last_cleanup > 60:
            with self.connect() as db:
                db.execute('DELETE FROM identities WHERE last_seen<?', (now-self.settings['retention_hours']*3600,))
            self.last_cleanup = now

    def candidate(self, feature, camera, track, now):
        scored = []
        for gid, identity in self.identities.items():
            if now-identity['last_seen'] > self.settings['gallery_seconds']:
                continue
            occupied = [(cam, tid) for (cam, tid), local in self.local.items()
                        if local.get('gid') == gid and now-local.get('present_at', local['seen']) < 3 and (cam, tid) != (camera, track)]
            if any(cam == camera for cam, _ in occupied):
                continue
            if any(not any(set(pair) == {camera, cam} for pair in self.settings['overlap_pairs']) for cam, _ in occupied):
                continue
            if identity['last_camera'] != camera:
                overlap = any(set(pair) == {camera, identity['last_camera']} for pair in self.settings['overlap_pairs'])
                if not overlap and now-identity['last_seen'] < self.settings['min_transition_seconds']:
                    continue
            scored.append((float(np.dot(feature, identity['feature'])), gid))
        scored.sort(reverse=True)
        if not scored or scored[0][0] < self.settings['threshold']:
            return None, None, False
        if len(scored) > 1 and scored[0][0]-scored[1][0] < self.settings['margin']:
            return None, None, True
        return scored[0][1], scored[0][0], False

    def observe(self, camera, track, feature, box, thumbnail, now):
        self.cleanup(now)
        feature = unit(feature)
        key = (camera, track)
        local = self.local.get(key)
        if local and local.get('gid') is not None and local['gid'] not in self.identities:
            self.local.pop(key, None)
            local = None
        if local and local.get('gid') in self.identities:
            gid = local['gid']
            similarity = float(np.dot(feature, self.identities[gid]['feature']))
            if similarity >= .55:
                identity = self.identities[gid]
                identity.update(feature=unit(.95*identity['feature']+.05*feature), last_seen=now, last_camera=camera)
                local.update(seen=now, box=list(box))
                with self.connect() as db:
                    db.execute('UPDATE identities SET last_seen=?,last_camera=?,feature=?,thumbnail=? WHERE id=?',
                               (now, camera, identity['feature'].tobytes(), thumbnail, gid))
                    db.execute('UPDATE visits SET last_seen=? WHERE seq=?', (now, local['visit']))
                return self.annotation(local)
            self.local.pop(key, None)
            local = None
        if not local:
            local = {'seen': now, 'features': [], 'box': list(box)}
            self.local[key] = local
        local.update(seen=now, box=list(box))
        local['features'].append(feature)
        local['features'] = local['features'][-self.settings['confirmations']:]
        if len(local['features']) < self.settings['confirmations']:
            return None
        pooled = unit(np.mean(local['features'], axis=0))
        # Do not bind a track whose appearance has changed during confirmation.
        if min(float(np.dot(pooled, item)) for item in local['features']) < .7:
            local['features'] = [feature]
            return None
        gid, score, ambiguous = self.candidate(pooled, camera, track, now)
        if ambiguous:
            return None
        association = 'new'
        with self.connect() as db:
            if gid is None:
                cursor = db.execute('INSERT INTO identities(model,first_seen,last_seen,last_camera,feature,thumbnail) VALUES(?,?,?,?,?,?)',
                                    (MODEL_TAG, now, now, camera, pooled.tobytes(), thumbnail))
                gid = cursor.lastrowid
                self.identities[gid] = {'feature': pooled, 'last_seen': now, 'last_camera': camera}
            else:
                identity = self.identities[gid]
                association = 'cross_camera_candidate' if identity['last_camera'] != camera else 'reappearance'
                # Retain the original descriptor across cameras to reduce identity drift.
                identity.update(last_seen=now, last_camera=camera)
                db.execute('UPDATE identities SET last_seen=?,last_camera=?,thumbnail=? WHERE id=?', (now, camera, thumbnail, gid))
            cursor = db.execute('INSERT INTO visits(identity_id,camera_id,local_track,started_at,last_seen,similarity,association) VALUES(?,?,?,?,?,?,?)',
                                (gid, camera, track, now, now, score, association))
        local.update(gid=gid, visit=cursor.lastrowid, similarity=score, association=association)
        local.pop('features', None)
        return self.annotation(local)

    def annotation(self, local):
        return {'global_id': self.public_id(local['gid']),
                'reid_similarity': round(local['similarity'], 3) if local.get('similarity') is not None else None,
                'reid_association': local['association']}

    def list(self, limit=50, camera_id=None, identity_id=None):
        with self.connect() as db:
            rows = db.execute('''SELECT i.id,i.first_seen,i.last_seen,i.last_camera,
                (SELECT count(DISTINCT camera_id) FROM visits WHERE identity_id=i.id) AS camera_count
                FROM identities i WHERE (? IS NULL OR i.id=?)
                AND (? IS NULL OR EXISTS(SELECT 1 FROM visits v WHERE v.identity_id=i.id AND v.camera_id=?))
                ORDER BY i.last_seen DESC LIMIT ?''', (identity_id, identity_id, camera_id, camera_id, limit)).fetchall()
            result = []
            for row in rows:
                visits = [dict(v) for v in db.execute('SELECT camera_id,local_track,started_at,last_seen,similarity,association FROM visits WHERE identity_id=? ORDER BY seq DESC LIMIT 50', (row['id'],)).fetchall()[::-1]]
                result.append({**dict(row), 'id': self.public_id(row['id']), 'visits': visits,
                               'thumbnail': f"/api/reid/identities/{self.public_id(row['id'])}/thumbnail",
                               'active': time.time()-row['last_seen'] < 6,
                               'association_label': '外观候选关联，待核验'})
            return result

    def thumbnail(self, number):
        with self.connect() as db:
            row = db.execute('SELECT thumbnail FROM identities WHERE id=?', (number,)).fetchone()
            return row['thumbnail'] if row else None


class AppearanceEncoder:
    def __init__(self):
        from openvino import Core
        model = ROOT / 'models/reid' / (MODEL_NAME+'.xml')
        self.compiled = Core().compile_model(str(model), 'CPU', {'INFERENCE_NUM_THREADS': 2, 'NUM_STREAMS': 1})
        self.input = self.compiled.input(0)
        self.output = self.compiled.output(0)
        self.last_ms = 0

    def encode(self, crop):
        import cv2
        started = time.perf_counter()
        # OMZ model requires BGR, NCHW, unnormalized 0..255 pixels.
        blob = cv2.resize(crop, (128, 256)).transpose(2, 0, 1)[None].astype(np.float32)
        feature = unit(self.compiled({self.input: blob})[self.output])
        self.last_ms = round((time.perf_counter()-started)*1000, 2)
        return feature


class ReIDService:
    def __init__(self, db_path=None, config_path=None):
        self.settings = load_config(config_path)
        self.gallery = Gallery(db_path or os.environ.get('MONITOR_REID_DB') or ROOT/'data/reid.sqlite3', self.settings)
        self.encoder = None
        self.error = ''
        self.lock = threading.RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='reid')
        self.pending = set()
        self.sampled_at = {}
        self.crop_at = {}
        self.processed = 0
        self.skipped = 0

    def load(self):
        if not self.settings['enabled']:
            return
        try:
            self.encoder = AppearanceEncoder()
            log.info('ReID 模型已加载：%s，CPU 2 线程', MODEL_NAME)
        except Exception as exc:
            self.error = type(exc).__name__
            log.warning('ReID 模型不可用：%s；检测继续运行', self.error)

    def update(self, camera, jpeg, persons, stamp):
        if not self.encoder:
            return
        now = time.time()
        with self.lock:
            for person in persons:
                local = self.gallery.local.get((camera, person.get('track')))
                if local:
                    local['present_at'] = stamp
                annotation_age = max(3, self.settings['sample_interval'] * math.ceil(40/self.settings['max_crops']) + 1)
                if (local and local.get('gid') is not None and now-local['seen'] < annotation_age
                        and iou(person['box'], local['box']) >= .35):
                    person.update(self.gallery.annotation(local))
            if camera in self.pending or now-self.sampled_at.get(camera, 0) < self.settings['sample_interval']:
                return
            copied = [{'track': p['track'], 'box': list(p['box']), 'score': p.get('score', 0)}
                      for p in persons if p.get('track') is not None]
            if not copied:
                return
            self.pending.add(camera)
            self.sampled_at[camera] = now
        self.executor.submit(self._process, camera, jpeg, copied, stamp)

    def _process(self, camera, jpeg, persons, stamp):
        try:
            if time.time()-stamp > 2:
                return
            import cv2
            image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                return
            h, w = image.shape[:2]
            persons.sort(key=lambda person: self.crop_at.get((camera, person['track']), 0))
            count = 0
            for person in persons:
                if count >= self.settings['max_crops']:
                    break
                x1,y1,x2,y2 = [int(v) for v in person['box']]
                x1,y1,x2,y2 = max(0,x1),max(0,y1),min(w,x2),min(h,y2)
                if person['score'] < .4 or x2-x1 < 24 or y2-y1 < 64:
                    self.skipped += 1
                    continue
                crop = image[y1:y2,x1:x2]
                if cv2.Laplacian(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var() < 12:
                    self.skipped += 1
                    continue
                feature = self.encoder.encode(crop)
                ok, thumb = cv2.imencode('.jpg', cv2.resize(crop, (64,128)), [cv2.IMWRITE_JPEG_QUALITY,70])
                with self.lock:
                    self.gallery.observe(camera, person['track'], feature, person['box'], thumb.tobytes() if ok else None, stamp)
                    self.crop_at[(camera,person['track'])] = time.time()
                    self.processed += 1
                count += 1
            # Bound auxiliary scheduler state as tracks are retired.
            if len(self.crop_at) > 2000:
                self.crop_at = {key:value for key,value in self.crop_at.items() if time.time()-value < 60}
        except Exception as exc:
            self.error = type(exc).__name__
            log.warning('ReID 抽样处理失败：%s', self.error)
        finally:
            with self.lock:
                self.pending.discard(camera)

    def status(self):
        with self.lock:
            return {'enabled': self.settings['enabled'], 'ready': self.encoder is not None,
                    'model': MODEL_NAME, 'device': 'CPU', 'error': self.error,
                    'processed_crops': self.processed, 'skipped_crops': self.skipped,
                    'last_inference_ms': self.encoder.last_ms if self.encoder else None,
                    'threshold': self.settings['threshold'], 'margin': self.settings['margin'],
                    'sample_interval': self.settings['sample_interval'],
                    'retention_hours': self.settings['retention_hours'],
                    'gallery_seconds': self.settings['gallery_seconds']}

    def close(self):
        self.executor.shutdown(wait=True, cancel_futures=True)
