import asyncio
from collections import namedtuple
import csv
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
try:
 import httpx
except ImportError:
 httpx=None
from fastapi import FastAPI
from config import NotifyConfig
from event_store import EventStore
from operations import (EvidenceStorage,OperationsPolicy,StorageBlocked,OperationsService,
                        build_operations_api,classify_camera,day_range,csv_cell,GIB,MIB)
from alerts import AlertManager
Usage=namedtuple('usage','total used free')
def sample(i=0,**overrides):
 return {'id':f'{i:012x}','ts':time.time(),'camera_id':'cam-test','kind':'leave','snapshot':'/image.jpg','video':'','video_status':'pending',**overrides}

class StorageAndHealthTests(unittest.TestCase):
 def test_reserved_space_accounts_for_temporary_copies(self):
  storage=EvidenceStorage(Path('.'))
  with patch('operations.shutil.disk_usage',return_value=Usage(100*GIB,97*GIB,3*GIB)):
   storage.require_video(100*MIB)
   with self.assertRaises(StorageBlocked):storage.require_video(500*MIB)
  with patch('operations.shutil.disk_usage',return_value=Usage(100*GIB,99*GIB,128*MIB)):
   self.assertFalse(storage.permit_snapshot(100))
   self.assertEqual(storage.disk()['level'],'critical')
 def test_distinguishes_preview_from_inference(self):
  preview={'state':'online','frame_age_ms':100,'fps':12,'mode':'h264'}
  source={'state':'error','frame_age_ms':9000}
  detector={'enabled':True,'ready':True,'last_result_age_ms':100,'interval':1.5}
  policy=OperationsPolicy()
  self.assertEqual(classify_camera(preview,source,detector,policy)['reason'],'detection_source_unavailable')
  source=preview
  self.assertEqual(classify_camera(preview,source,{**detector,'last_result_age_ms':None},policy)['reason'],'detection_stale')
  self.assertEqual(classify_camera({**preview,'mode':'snapshot'},source,detector,policy)['reason'],'snapshot_fallback')
  self.assertEqual(classify_camera({**preview,'frame_age_ms':None},source,detector,policy)['reason'],'preview_unavailable')
  self.assertEqual(classify_camera(preview,source,detector,policy)['reason'],'normal')
 def test_long_interval_is_not_a_false_stall(self):
  status={'state':'online','frame_age_ms':100,'mode':'rtsp'}
  detect={'enabled':True,'ready':True,'last_result_age_ms':9000,'interval':5}
  self.assertEqual(classify_camera(status,status,detect,OperationsPolicy())['reason'],'normal')
 def test_policy_rejects_bad_values_and_unknown_keys(self):
  with tempfile.TemporaryDirectory() as folder:
   path=Path(folder)/'policy.json'
   for value in [{'video_reserve_gib':-1},{'frame_stale_seconds':True},{'x':1},{'video_reserve_gib':20}]:
    path.write_text(json.dumps(value))
    with self.assertRaises(ValueError):OperationsPolicy.load(path)
 def test_local_day_and_csv_formula_protection(self):
  day,start,end=day_range('2026-12-01')
  self.assertEqual(end-start,86400);self.assertEqual(start,1796054400)
  self.assertEqual(csv_cell(' \t=HYPERLINK("bad")'),'\' \t=HYPERLINK("bad")')
 def test_inventory_does_not_follow_symlinks(self):
  with tempfile.TemporaryDirectory() as folder:
   directory=Path(folder);(directory/'abcdef123456.jpg').write_bytes(b'abc');(directory/'outside.bin').write_bytes(b'x'*100)
   (directory/'abcdef123457.jpg').symlink_to(directory/'outside.bin')
   result=EvidenceStorage(directory).summary();self.assertEqual(result['evidence_files'],1);self.assertEqual(result['evidence_bytes'],3)

class AlertProtectionTests(unittest.IsolatedAsyncioTestCase):
 async def test_memory_eviction_keeps_pending_review_evidence_and_database(self):
  with tempfile.TemporaryDirectory() as folder:
   root=Path(folder);store=EventStore(root/'events.db');store.initialize();pending=[]
   manager=AlertManager(NotifyConfig(),max_events=1,store=store)
   async def record_clip(camera_id,event_id,ts):
    path=root/f'{event_id}.mp4';path.write_bytes(b'fixture-video');return path
   manager.clip_recorder=record_clip
   camera=type('Camera',(),{'id':'cam-test','name':'测试镜头'})()
   with patch('alerts.ALERT_DIR',root),patch('alerts.annotate',side_effect=lambda data,*args:data),patch('alerts.asyncio.create_task',side_effect=pending.append):
    first=await manager.record(camera,'leave','first',b'first-image')
    store.publish_analysis(first['id'],{})
    second=await manager.record(camera,'leave','second',b'second-image')
    for task in pending:await task
    self.assertEqual(len(manager.events),1)
    self.assertTrue((root/f"{first['id']}.jpg").exists())
    self.assertEqual(store.get(first['id'])['workflow'],'waiting_review')
    self.assertTrue(store.get(first['id'])['snapshot'])
    self.assertEqual(first['video_status'],'ready')
    self.assertTrue((root/f"{first['id']}.mp4").exists())
    self.assertEqual(store.get(first['id'])['video_status'],'ready')
 async def test_low_space_keeps_metadata_without_attempting_image_or_video(self):
  with tempfile.TemporaryDirectory() as folder:
   root=Path(folder);store=EventStore(root/'events.db');store.initialize();storage=EvidenceStorage(root);pending=[]
   manager=AlertManager(NotifyConfig(),store=store,evidence_storage=storage)
   async def blocked(*args):raise StorageBlocked('low disk')
   manager.clip_recorder=blocked
   camera=type('Camera',(),{'id':'cam-test','name':'测试镜头'})()
   with patch('alerts.ALERT_DIR',root),patch('operations.shutil.disk_usage',return_value=Usage(GIB,GIB,100*MIB)),patch('alerts.annotate') as annotate,patch('alerts.asyncio.create_task',side_effect=pending.append):
    event=await manager.record(camera,'leave','test',b'image')
    for task in pending:await task
    annotate.assert_not_called()
   saved=store.get(event['id']);self.assertEqual(saved['snapshot_status'],'storage_blocked');self.assertEqual(saved['video_status'],'storage_blocked');self.assertEqual(saved['workflow'],'queued')

class PersistentSummaryTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.store=EventStore(Path(self.tmp.name)/'events.db');self.store.initialize()
 def test_counts_entire_database_not_last_page(self):
  now=time.time()
  for i in range(205):self.store.add(sample(i,ts=now-3600))
  self.store.publish_analysis(sample(0)['id'],{});self.store.publish_analysis(sample(1)['id'],{})
  self.store.queue_review(sample(1)['id'],{'decision':'confirmed'});self.store.publish_review(sample(1)['id'])
  data=self.store.operating_summary(now,1800)
  self.assertEqual(data['total_events'],205);self.assertEqual(data['review_overdue'],1);self.assertEqual(data['reviewed'],1);self.assertEqual(data['analysis_queued'],203)
 def test_day_counts_exclude_next_midnight(self):
  _,start,end=day_range('2026-12-01')
  self.store.add(sample(0,ts=start));self.store.add(sample(1,ts=end-1));self.store.add(sample(2,ts=end));self.store.add(sample(3,ts=start-1))
  self.assertEqual(sum(r['count'] for r in self.store.counts(start,end,None)),2)

@unittest.skipUnless(httpx,'HTTP API tests run with .agent-venv Python')
class APITests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);root=Path(self.tmp.name);self.store=EventStore(root/'events.db');self.store.initialize()
  self.camera=type('Camera',(),{'name':'=unsafe'})()
  self.service=OperationsService({'cam-test':self.camera},{},{},{},lambda:self.store,EvidenceStorage(root))
  app=FastAPI();app.include_router(build_operations_api(self.service));self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test');self.addAsyncCleanup(self.client.aclose)
 async def test_report_uses_persistent_counts_and_safe_csv(self):
  _,start,_=day_range('2026-12-01');self.store.add(sample(1,ts=start+1))
  response=await self.client.get('/api/operations/report?day=2026-12-01');self.assertEqual(response.status_code,200);self.assertEqual(response.json()['total'],1)
  response=await self.client.get('/api/operations/report.csv?day=2026-12-01');self.assertEqual(response.status_code,200)
  records=list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))));self.assertEqual(records[1][3],"'=unsafe");self.assertIn('attachment;',response.headers['content-disposition'])
 async def test_invalid_dates_are_rejected(self):
  for value in ['2026-02-31','bad']:
   response=await self.client.get('/api/operations/report?day='+value);self.assertIn(response.status_code,(400,422))
 async def test_database_failure_is_reported_without_hiding_other_health(self):
  import sqlite3
  self.service.cameras={}
  with patch.object(self.store,'operating_summary',side_effect=sqlite3.OperationalError('unavailable')):
   response=await self.client.get('/api/operations/status')
  self.assertEqual(response.status_code,200)
  self.assertIsNone(response.json()['events'])
  self.assertEqual(response.json()['issues'][0]['code'],'event_store_unavailable')
 async def test_disabled_event_store_is_not_zero_events(self):
  self.service.get_store=lambda:None
  response=await self.client.get('/api/operations/report');self.assertEqual(response.status_code,503)

if __name__=='__main__':unittest.main()
