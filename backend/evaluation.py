"""Reproducible event evaluation against human-labelled observation windows."""
from collections import defaultdict
from bisect import bisect_left
from datetime import datetime
import json
import math
import random
from zoneinfo import ZoneInfo

LABELS = {'normal', 'leave', 'sleep', 'unknown', 'unlabelled'}


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError('时间必须是非负、有限的 Unix 秒')
    return float(value)


def validate_dataset(data):
    if not isinstance(data, dict) or type(data.get('version')) is not int or data.get('version') != 1:
        raise ValueError('评测文件需要 version=1 和 observations 数组')
    rows = data.get('observations')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 10000:
        raise ValueError('观察时段数量应为 1–10000')
    groups = defaultdict(list)
    clean = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('观察时段格式无效')
        camera = row.get('camera_id')
        post = row.get('workstation_id')
        if not isinstance(camera, str) or not 1 <= len(camera) <= 100:
            raise ValueError('需要有效摄像头编号')
        if post is not None and (type(post) is not int or not 1 <= post <= 9999):
            raise ValueError('岗位编号应为整数；整幅 ROI 使用 null')
        start, end = number(row.get('start')), number(row.get('end'))
        if end <= start or end - start > 86400:
            raise ValueError('观察时段需要开始早于结束，且不超过 24 小时')
        label = row.get('label')
        if not isinstance(label, str) or label not in LABELS:
            raise ValueError('标注应为 normal/leave/sleep/unknown/unlabelled')
        expected = row.get('expected_at')
        if expected is not None:
            expected = number(expected)
            if label not in ('leave', 'sleep') or not start <= expected < end:
                raise ValueError('expected_at 只用于异常时段，且应位于该时段内')
        item = {'camera_id': camera, 'workstation_id': post, 'start': start,
                'end': end, 'label': label, 'expected_at': expected}
        for key in ('condition', 'source', 'note'):
            value = row.get(key, '')
            if not isinstance(value, str) or len(value) > 500:
                raise ValueError('场景、来源和备注应为不超过 500 字的文本')
            item[key] = value
        clean.append(item)
        groups[camera, post].append(item)
    for rows in groups.values():
        ordered = sorted(rows, key=lambda r: r['start'])
        if any(a['end'] > b['start'] for a, b in zip(ordered, ordered[1:])):
            raise ValueError('同一摄像头和岗位的观察时段不能重叠')
    return clean


def evaluate(data, events):
    observations = validate_dataset(data)
    output = []
    indexed = defaultdict(list)
    for event in events:
        indexed[event['camera_id'], event.get('workstation_id')].append(event)
    times = {}
    for key, group in indexed.items():
        group.sort(key=lambda e: (e['ts'], e['id']))
        times[key] = [e['ts'] for e in group]
    for row in observations:
        # Trigger-time matching, one detected event per labelled abnormal interval.
        key = row['camera_id'], row['workstation_id']
        group, stamps = indexed.get(key, []), times.get(key, [])
        candidates = group[bisect_left(stamps, row['start']):bisect_left(stamps, row['end'])]
        valid = row['label'] in ('normal', 'leave', 'sleep')
        eligible = [e for e in candidates if e['kind'] == row['label']
                    and (row['expected_at'] is None or e['ts'] >= row['expected_at'])] if valid else []
        hit = min(eligible, key=lambda e: (e['ts'], e['id'])) if eligible else None
        output.append({**row, 'event_ids': [e['id'] for e in candidates],
                       'true_positive': int(hit is not None),
                       'false_positive': len(candidates) - int(hit is not None) if valid else 0,
                       'false_negative': int(valid and row['label'] != 'normal' and hit is None),
                       'trigger_delay_seconds': hit['ts'] - row['expected_at']
                           if hit and row['expected_at'] is not None else None})

    def summary(rows):
        tp = sum(r['true_positive'] for r in rows)
        fp = sum(r['false_positive'] for r in rows)
        fn = sum(r['false_negative'] for r in rows)
        seconds = sum(r['end'] - r['start'] for r in rows if r['label'] in ('normal', 'leave', 'sleep'))
        total_seconds = sum(r['end'] - r['start'] for r in rows)
        delays = [r['trigger_delay_seconds'] for r in rows if r['trigger_delay_seconds'] is not None]
        return {'true_positive': tp, 'false_positive': fp, 'false_negative': fn,
                'precision': tp / (tp + fp) if tp + fp else None,
                'recall': tp / (tp + fn) if tp + fn else None,
                'labelled_seconds': seconds, 'sampled_seconds': total_seconds,
                'annotation_coverage': seconds / total_seconds if total_seconds else None,
                'false_positives_per_post_hour': fp / (seconds / 3600) if seconds else None,
                'mean_trigger_delay_seconds': sum(delays) / len(delays) if delays else None,
                'monitoring_coverage': None}

    groups = defaultdict(list)
    for row in output:
        groups[row['camera_id'], row['workstation_id'], row['condition']].append(row)
    return {'version': 1, 'matching': 'trigger_time_in_half_open_window_one_to_one',
            'summary': summary(output),
            'groups': [{'camera_id': key[0], 'workstation_id': key[1], 'condition': key[2],
                        **summary(rows)} for key, rows in groups.items()],
            'observations': output,
            'note': '仅统计人工标注时段；每个异常时段标注一次事件，多个异常需拆分时段。unknown/unlabelled 不计入准确率。'
                    '未填 expected_at 时不计算触发延迟。标注覆盖率不等于监测在线率；需抽查无告警录像才能发现漏报。'}


def make_template(day, posts):
    start = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    rng = random.Random(day)
    rows = []
    for camera, post in posts:
        # Reproducible sampling plan, never synthetic ground truth.
        ts = start + rng.randrange(0, 24 * 60 - 5) * 60
        rows.append({'camera_id': camera, 'workstation_id': post, 'start': ts, 'end': ts + 300,
                     'label': 'unlabelled', 'expected_at': None, 'condition': '', 'source': '',
                     'note': '请从原始录像核对此时段；若无录像，保留 unlabelled。可另加异常时段。'})
    return {'version': 1, 'timezone': 'Asia/Shanghai', 'date': day, 'observations': rows}


def build_evaluation_api(get_store, get_posts):
    import asyncio
    from fastapi import APIRouter, HTTPException, Request, Query
    from fastapi.responses import Response
    router = APIRouter(prefix='/api/evaluation')

    @router.get('/template')
    async def template(day: str = Query(pattern=r'^\d{4}-\d{2}-\d{2}$')):
        try:
            data = make_template(day, get_posts())
        except ValueError:
            raise HTTPException(400, '日期无效')
        return Response(json.dumps(data, ensure_ascii=False, indent=2), media_type='application/json',
                        headers={'Content-Disposition': f'attachment; filename="evaluation-{day}.json"'})

    @router.post('/report')
    async def report(request: Request):
        store = get_store()
        if not store:
            raise HTTPException(503, '事件库未启用')
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 2 * 1024 * 1024:
                raise HTTPException(413, '评测文件不能超过 2 MB')
        try:
            data = json.loads(body)
            rows = validate_dataset(data)
            events = await asyncio.to_thread(store.evaluation_events,
                min(r['start'] for r in rows), max(r['end'] for r in rows))
            return await asyncio.to_thread(evaluate, data, events)
        except (ValueError, TypeError, KeyError):
            raise HTTPException(400, '标注文件无效：检查字段、时间范围和时段重叠')
    return router
