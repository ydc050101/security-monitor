"""Atomic workstation settings. Public API never returns camera URLs or credentials."""
import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import uuid
from fastapi import APIRouter, HTTPException
from config import _detection, _merge
from duty import normalize_posts, legacy_posts, evaluate_duty

class RevisionConflict(Exception):pass
class MissingCamera(Exception):pass
class WorkstationRepository:
    def __init__(self,path):self.path=Path(path)
    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        fd=os.open(str(self.path)+'.lock',os.O_RDWR|os.O_CREAT,0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX);yield
        finally:fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)
    def camera(self,data,cid):
        item=next((c for c in data.get('cameras',[]) if str(c.get('id'))==cid),None)
        if item is None:raise MissingCamera()
        cfg=_detection(_merge(data.get('detection') or {},item.get('detection') or {}))
        return item,cfg
    def public(self,data,cid):
        item,cfg=self.camera(data,cid)
        posts=cfg.workstation_rules or legacy_posts(cfg.workstations)
        canonical={'workstations':posts,'require_presence':cfg.workstations_require_presence,'configured':bool(cfg.workstations or cfg.workstations_configured)}
        revision=hashlib.sha256(json.dumps(canonical,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
        now=time.time()
        return {'camera_id':cid,'camera_name':item.get('name',cid),'revision':revision,'workstations':posts,'configured':canonical['configured'],'require_presence':cfg.workstations_require_presence,'observed_at':now,'duty':{str(p['id']):evaluate_duty(p,now) for p in posts}}
    def get(self,cid):
        with self.locked():return self.public(json.loads(self.path.read_text()),cid)
    def replace(self,data):
        content=json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+'\n'
        fd,name=tempfile.mkstemp(prefix='.'+self.path.name+'.',dir=self.path.parent)
        try:
            os.fchmod(fd,self.path.stat().st_mode & 0o777)
            with os.fdopen(fd,'w') as f:f.write(content);f.flush();os.fsync(f.fileno())
            os.replace(name,self.path)
        finally:
            if os.path.exists(name):os.unlink(name)
    def save(self,cid,revision,posts):
        rules=normalize_posts(posts,time.time())
        with self.locked():
            raw=self.path.read_bytes();data=json.loads(raw)
            current=self.public(data,cid)
            if current['revision']!=revision:raise RevisionConflict()
            item,_=self.camera(data,cid)
            # Keep the previous complete file private for recovery; never expose it via HTTP.
            backups=self.path.parent/'.workstation-history';backups.mkdir(mode=0o700,exist_ok=True)
            backup=backups/f'{time.time_ns()}-{uuid.uuid4().hex[:8]}.json'
            fd=os.open(backup,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'wb') as f:f.write(raw)
            detection=item.setdefault('detection',{})
            detection.update(workstation_rules=rules,workstations=[r['box'] for r in rules],workstations_configured=True)
            self.replace(data)
            result=self.public(data,cid)
            log_path=self.path.parent/'.workstation-history'/'changes.jsonl'
            try:
                fd=os.open(log_path,os.O_APPEND|os.O_WRONLY|os.O_CREAT,0o600)
                with os.fdopen(fd,'a') as file:file.write(json.dumps({'ts':time.time(),'camera_id':cid,'previous_revision':revision,'revision':result['revision'],'post_count':len(rules)},ensure_ascii=False)+'\n')
                result['audit_recorded']=True
            except OSError:result['audit_recorded']=False
            result['saved_at']=time.time()
            return result
    def save_roi(self,cid,roi):
        with self.locked():
            data=json.loads(self.path.read_text());item,_=self.camera(data,cid)
            item.setdefault('detection',{})['roi']=roi;self.replace(data)

def build_workstation_api(cameras,ais,path_provider):
    router=APIRouter()
    apply_lock=asyncio.Lock()
    def repository():return WorkstationRepository(path_provider())
    def valid(cid):
        if cid not in cameras:raise HTTPException(404,'摄像头不存在')
    @router.get('/api/cameras/{cid}/workstations')
    async def read(cid:str):
        valid(cid)
        try:return await asyncio.to_thread(repository().get,cid)
        except MissingCamera:raise HTTPException(404,'配置中找不到摄像头')
        except (OSError,ValueError):raise HTTPException(503,'岗位配置暂不可读取')
    @router.put('/api/cameras/{cid}/workstations')
    async def save(cid:str,payload:dict):
        async with apply_lock:
            valid(cid)
            if set(payload)!={'revision','workstations'} or not isinstance(payload['revision'],str):raise HTTPException(400,'保存需要配置版本和岗位列表')
            try:result=await asyncio.to_thread(repository().save,cid,payload['revision'],payload['workstations'])
            except RevisionConflict:raise HTTPException(409,'岗位配置已被其他页面修改，请重新载入后保存')
            except MissingCamera:raise HTTPException(404,'配置中找不到摄像头')
            except ValueError as exc:raise HTTPException(400,str(exc))
            except OSError:raise HTTPException(503,'岗位配置写入失败，修改尚未应用')
            rules=result['workstations']
            # Inference results are applied on this event loop too. Switching is atomic here.
            if cid in ais:ais[cid].apply_workstation_config(rules)
            else:
                cfg=cameras[cid].cfg.detection;cfg.workstation_rules=rules;cfg.workstations=[r['box'] for r in rules];cfg.workstations_configured=True
            return result
    @router.post('/api/cameras/{cid}/workstations/preview')
    async def preview(cid:str,payload:dict):
        valid(cid)
        if set(payload)-{'workstations','at'}:raise HTTPException(400,'预览字段无效')
        try:
            rules=normalize_posts(payload.get('workstations'),time.time());at=payload.get('at',time.time())
            if type(at) not in (int,float) or not 0<=at<=4102444800:raise ValueError('预览时间无效')
            return {'at':at,'duty':{str(p['id']):evaluate_duty(p,at) for p in rules}}
        except ValueError as exc:raise HTTPException(400,str(exc))
    return router
