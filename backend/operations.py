"""Read-only operating health, evidence headroom and persistent duty reports."""
from __future__ import annotations
import asyncio
import csv
from dataclasses import dataclass
from datetime import date, datetime, time as daytime, timedelta
import io
import json
import math
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
try:
    from .maintenance import audit_evidence
except ImportError:
    from maintenance import audit_evidence

GIB=1024**3
MIB=1024**2
ZONE=ZoneInfo('Asia/Shanghai')
@dataclass(frozen=True)
class OperationsPolicy:
    frame_stale_seconds:float=8
    detection_stale_seconds:float=6
    review_overdue_minutes:float=30
    storage_warning_gib:float=5
    storage_warning_percent:float=10
    video_reserve_gib:float=2
    snapshot_reserve_mib:float=256
    @classmethod
    def load(cls,path):
        values=json.loads(Path(path).read_text()) if Path(path).exists() else {}
        allowed={
            'frame_stale_seconds':(2,120),'detection_stale_seconds':(2,300),
            'review_overdue_minutes':(1,10080),'storage_warning_gib':(.25,1024),
            'storage_warning_percent':(1,50),'video_reserve_gib':(.1,1024),
            'snapshot_reserve_mib':(16,4096),
        }
        if not isinstance(values,dict) or set(values)-set(allowed):raise ValueError('运行保障配置字段无效')
        result={}
        for key,value in values.items():
            low,high=allowed[key]
            if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or not low<=value<=high:raise ValueError('运行保障配置数值无效：'+key)
            result[key]=float(value)
        policy=cls(**result)
        if policy.storage_warning_gib<policy.video_reserve_gib:raise ValueError('存储预警容量必须不小于录像预留容量')
        if policy.video_reserve_gib*1024<policy.snapshot_reserve_mib:raise ValueError('录像预留容量必须不小于截图预留容量')
        return policy

class StorageBlocked(RuntimeError):pass
class EvidenceStorage:
    def __init__(self,directory,policy=None):
        self.directory=Path(directory);self.policy=policy or OperationsPolicy();self.lock=threading.Lock();self.cached=None;self.cached_at=0
    def disk(self):
        usage=shutil.disk_usage(self.directory)
        free_percent=round(usage.free/max(1,usage.total)*100,1)
        video=usage.free>=self.policy.video_reserve_gib*GIB
        snapshot=usage.free>=self.policy.snapshot_reserve_mib*MIB
        level='critical' if not video else 'warning' if usage.free<self.policy.storage_warning_gib*GIB or free_percent<self.policy.storage_warning_percent else 'ok'
        return {'total_bytes':usage.total,'used_bytes':usage.used,'free_bytes':usage.free,'free_percent':free_percent,'level':level,'video_writable':video,'snapshot_writable':snapshot,'video_reserve_bytes':int(self.policy.video_reserve_gib*GIB),'snapshot_reserve_bytes':int(self.policy.snapshot_reserve_mib*MIB)}
    def permit_snapshot(self,expected=0):
        try:return shutil.disk_usage(self.directory).free-max(0,expected)>=self.policy.snapshot_reserve_mib*MIB
        except OSError:return False
    def require_video(self,expected=0):
        try:free=shutil.disk_usage(self.directory).free
        except OSError:raise StorageBlocked('证据存储不可用，保留事件记录。')
        # Raw data and MP4 temporarily coexist; retain two extra copies as headroom.
        if free-max(0,expected)*3<self.policy.video_reserve_gib*GIB:raise StorageBlocked('证据存储空间不足，已暂停新增录像并保留事件记录。')
    def summary(self):
        disk=self.disk()
        with self.lock:
            if self.cached is None or time.monotonic()-self.cached_at>30:
                size=count=0
                for path in self.directory.iterdir():
                    if not re.fullmatch(r'[0-9a-f]{12}\.(jpg|mp4|h264|mjpeg|mp4\.part)',path.name) or path.is_symlink():continue
                    try:
                        if path.is_file():size+=path.stat().st_size;count+=1
                    except OSError:continue
                self.cached={'evidence_bytes':size,'evidence_files':count};self.cached_at=time.monotonic()
            return {**disk,**self.cached,'retention':'preserve','automatic_deletion':False}

def day_range(value=None):
    target=date.fromisoformat(value) if value else datetime.now(ZONE).date()
    start=datetime.combine(target,daytime.min,ZONE)
    return target.isoformat(),start.timestamp(),(start+timedelta(days=1)).timestamp()

def classify_camera(preview,source,detect,policy):
    def fresh(status):return status.get('state')=='online' and status.get('frame_age_ms') is not None and status['frame_age_ms']<=policy.frame_stale_seconds*1000
    preview_ok=fresh(preview);source_ok=fresh(source)
    enabled=bool(detect.get('enabled'))
    result_age=detect.get('last_result_age_ms')
    reason='normal';level='ok'
    if not preview_ok:reason='preview_unavailable';level='critical'
    elif enabled and not source_ok:reason='detection_source_unavailable';level='critical'
    elif enabled and not detect.get('ready'):reason='detector_unavailable';level='critical'
    elif enabled and (result_age is None or result_age>max(policy.detection_stale_seconds,3*float(detect.get('interval') or 1.5))*1000):reason='detection_stale';level='warning'
    elif preview.get('mode')=='snapshot':reason='snapshot_fallback';level='warning'
    elif not enabled:reason='detection_disabled';level='info'
    return {'level':level,'reason':reason,'preview_state':preview.get('state','unknown'),'preview_mode':preview.get('mode','unknown'),'preview_fps':preview.get('fps',0),'preview_frame_age_ms':preview.get('frame_age_ms'),'detection_source_state':source.get('state','unknown'),'detection_source_frame_age_ms':source.get('frame_age_ms'),'detection_enabled':enabled,'detector_ready':bool(detect.get('ready')),'detection_state':detect.get('state','unknown'),'last_result_age_ms':result_age,'interval_seconds':detect.get('interval')}

class OperationsService:
    def __init__(self,cameras,videos,detect_streams,ais,get_store,storage,policy=None):
        self.cameras=cameras;self.videos=videos;self.detect_streams=detect_streams;self.ais=ais;self.get_store=get_store;self.storage=storage;self.policy=policy or storage.policy
        self._summary_lock=threading.Lock();self._summary_at=0;self._summary_cache=None
        self._audit_lock=threading.Lock();self._audit_at=0;self._audit_cache=None
    def camera_health(self):
        rows=[]
        for cid,camera in self.cameras.items():
            jpeg=camera.status();video=self.videos[cid];preview=jpeg
            if camera.cfg.live_passthrough and jpeg.get('mode')!='snapshot':
                preview={**video.status(),'frame_age_ms':round(max(0,time.time()-video._last_frame_at)*1000) if video._last_frame_at else None}
            source=(self.detect_streams.get(cid) or camera).status()
            detect=self.ais[cid].status() if cid in self.ais else {'enabled':False}
            rows.append({'id':cid,'name':camera.name,**classify_camera(preview,source,detect,self.policy)})
        return rows
    def summary(self):
        with self._summary_lock:
            if self._summary_cache is not None and time.monotonic()-self._summary_at<2:return self._summary_cache
            self._summary_cache=self._build_summary();self._summary_at=time.monotonic()
            return self._summary_cache
    def _build_summary(self):
        now=time.time();rows=self.camera_health();store=self.get_store();issues=[]
        try:storage=self.storage.summary()
        except OSError:storage={'level':'critical','free_bytes':None,'evidence_bytes':None,'evidence_files':None,'automatic_deletion':False,'error':'证据目录不可用'}
        try:events=store.operating_summary(now,self.policy.review_overdue_minutes*60) if store else None
        except (sqlite3.Error,OSError):
            events=None;issues.append({'level':'critical','code':'event_store_unavailable'})
        for row in rows:
            if row['level'] in ('critical','warning'):issues.append({'level':row['level'],'code':row['reason'],'camera_id':row['id'],'camera_name':row['name']})
        if storage['level']!='ok':issues.append({'level':storage['level'],'code':'storage_'+storage['level']})
        if events and events['review_overdue']:issues.append({'level':'warning','code':'review_overdue','count':events['review_overdue']})
        if events and events['analysis_failed']:issues.append({'level':'warning','code':'analysis_failed','count':events['analysis_failed']})
        if events and events['recording_stale']:issues.append({'level':'warning','code':'recording_stale','count':events['recording_stale']})
        rank={'critical':0,'warning':1,'info':2};issues.sort(key=lambda x:rank.get(x['level'],3))
        return {'observed_at':now,'timezone':'Asia/Shanghai','cameras':rows,'storage':storage,'events':events,'issues':issues,'policy':{'frame_stale_seconds':self.policy.frame_stale_seconds,'detection_stale_seconds':self.policy.detection_stale_seconds,'review_overdue_minutes':self.policy.review_overdue_minutes},'status':'critical' if any(i['level']=='critical' for i in issues) else 'warning' if issues else 'ok'}
    def integrity(self):
        store = self.get_store()
        if not store:
            raise HTTPException(503, '事件库未启用')
        with self._audit_lock:
            if self._audit_cache is None or time.monotonic() - self._audit_at > 60:
                self._audit_cache = audit_evidence(store.path, self.storage.directory)
                self._audit_at = time.monotonic()
            return self._audit_cache

    def report(self,value=None):
        value,since,until=day_range(value);store=self.get_store()
        if not store:raise HTTPException(503,'事件库未启用，无法生成完整值班日报')
        rows=store.counts(since,until,None)
        names={cid:cam.name for cid,cam in self.cameras.items()}
        for row in rows:row['camera_name']=names.get(row['camera_id'],row['camera_id'])
        total=sum(row['count'] for row in rows)
        def count(field,value):return sum(row['count'] for row in rows if row.get(field)==value)
        return {'date':value,'timezone':'Asia/Shanghai','since':since,'until':until,'observed_at':time.time(),'total':total,'leave':count('kind','leave'),'sleep':count('kind','sleep'),'waiting_review':count('workflow','waiting_review'),'reviewed':count('workflow','reviewed'),'confirmed':count('decision','confirmed'),'dismissed':count('decision','dismissed'),'insufficient':count('decision','insufficient'),'rows':rows,'scope':'event_time_day','note':'按事件发生日统计；复核状态为导出时状态。候选事件数量不是误报率或准确率。'}

def csv_cell(value):
    text=str(value if value is not None else '')
    return "'"+text if text.lstrip().startswith(('=','+','-','@')) else text

def build_operations_api(service):
    router=APIRouter(prefix='/api/operations')
    @router.get('/status')
    async def status():return await asyncio.to_thread(service.summary)
    @router.get('/evidence-integrity')
    async def integrity():
        try:
            return await asyncio.to_thread(service.integrity)
        except (OSError, ValueError, sqlite3.Error):
            raise HTTPException(503, '证据巡检失败，请检查数据库和影像目录')
    @router.get('/report')
    async def report(day:str|None=Query(default=None,pattern=r'^\d{4}-\d{2}-\d{2}$')):
        try:return await asyncio.to_thread(service.report,day)
        except ValueError:raise HTTPException(400,'日期无效')
    @router.get('/report.csv')
    async def report_csv(day:str|None=Query(default=None,pattern=r'^\d{4}-\d{2}-\d{2}$')):
        try:data=await asyncio.to_thread(service.report,day)
        except ValueError:raise HTTPException(400,'日期无效')
        labels={'leave':'离岗候选','sleep':'睡岗候选','queued':'排队分析','waiting_review':'待人工复核','review_queued':'复核归档中','reviewed':'已归档','failed':'分析失败','confirmed':'确认告警','dismissed':'驳回告警','insufficient':'证据不足'}
        output=io.StringIO(newline='');writer=csv.writer(output)
        writer.writerow(['日期','时区','摄像头编号','摄像头名称','事件类型','当前流程状态','人工结论','事件数'])
        for row in data['rows']:writer.writerow([data['date'],data['timezone'],csv_cell(row['camera_id']),csv_cell(row['camera_name']),labels.get(row['kind'],row['kind']),labels.get(row['workflow'],row['workflow']),labels.get(row['decision'],row['decision']) or '',row['count']])
        return Response(('\ufeff'+output.getvalue()).encode('utf-8'),media_type='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename="vision-duty-{data["date"]}.csv"','Cache-Control':'no-store'})
    return router
