import asyncio
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
import httpx
from fastapi import FastAPI
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'backend'))
from config import DetectionConfig
from workstation_api import WorkstationRepository,build_workstation_api

class WorkstationAPITests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.path=Path(self.temp.name)/'cameras.json'
  self.path.write_text(json.dumps({'cameras':[{'id':'test','url':'rtsp://user:secret@camera','name':'测试镜头','detection':{'workstations':[[.1,.1,.4,.8]]}}]}))
  self.applied=[]
  self.cam=SimpleNamespace(cfg=SimpleNamespace(detection=DetectionConfig()))
  app=FastAPI();app.include_router(build_workstation_api({'test':self.cam},{'test':SimpleNamespace(apply_workstation_config=lambda rules:self.applied.append(rules))},lambda:self.path))
  self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test');self.addAsyncCleanup(self.client.aclose)
 async def read(self):return (await self.client.get('/api/cameras/test/workstations')).json()
 async def test_safe_read_live_save_and_stale_version_conflict(self):
  before=await self.read();self.assertNotIn('secret',json.dumps(before))
  posts=before['workstations'];posts[0]['id']=7;posts[0]['name']='值守岗'
  result=await self.client.put('/api/cameras/test/workstations',json={'revision':before['revision'],'workstations':posts})
  self.assertEqual(result.status_code,200);self.assertEqual(self.applied[0][0]['id'],7)
  response=await self.client.put('/api/cameras/test/workstations',json={'revision':before['revision'],'workstations':[]})
  self.assertEqual(response.status_code,409);self.assertEqual(len(self.applied),1)
 async def test_preview_is_read_only_and_uses_china_timezone(self):
  original=self.path.read_bytes();data=await self.read();posts=data['workstations'];posts[0]['schedule']={'enabled':True,'timezone':'Asia/Shanghai','shifts':[{'days':[0],'start':'08:00','end':'18:00','breaks':[{'start':'12:00','end':'13:00'}]}]}
  at=datetime(2026,12,7,12,30,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
  response=await self.client.post('/api/cameras/test/workstations/preview',json={'workstations':posts,'at':at})
  self.assertEqual(response.status_code,200);self.assertEqual(response.json()['duty']['1']['reason'],'break');self.assertEqual(self.path.read_bytes(),original);self.assertFalse(self.applied)
 async def test_validation_and_failed_write_leave_runtime_unchanged(self):
  data=await self.read();bad=await self.client.put('/api/cameras/test/workstations',json={'revision':data['revision'],'workstations':[{'id':1,'box':[1,1,0,0]}]});self.assertEqual(bad.status_code,400)
  original=self.path.read_bytes()
  with patch.object(WorkstationRepository,'replace',side_effect=OSError('full disk')):
   response=await self.client.put('/api/cameras/test/workstations',json={'revision':data['revision'],'workstations':[]})
  self.assertEqual(response.status_code,503);self.assertEqual(self.path.read_bytes(),original);self.assertFalse(self.applied)
 async def test_concurrent_editors_cannot_overwrite_each_other(self):
  data=await self.read();posts=data['workstations'];other=json.loads(json.dumps(posts));other[0]['name']='另一个页面'
  responses=await asyncio.gather(*[self.client.put('/api/cameras/test/workstations',json={'revision':data['revision'],'workstations':value}) for value in [posts+[{**posts[0],'id':2}],other]])
  self.assertEqual(sorted(r.status_code for r in responses),[200,409]);self.assertEqual(len(self.applied),1)
 async def test_unknown_camera_and_invalid_preview(self):
  self.assertEqual((await self.client.get('/api/cameras/missing/workstations')).status_code,404)
  self.assertEqual((await self.client.post('/api/cameras/test/workstations/preview',json={'workstations':[],'at':-1})).status_code,400)

if __name__=='__main__':unittest.main()
