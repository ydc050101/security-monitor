import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from annotations import AnnotationService, AnnotationError, Conflict, MissingEvidence, MissingSample, build_annotation_api
from event_store import EventStore
from PIL import Image


def jpeg(color='red'):
    output=io.BytesIO();Image.new('RGB',(320,180),color).save(output,format='JPEG');return output.getvalue()


class AnnotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.store=EventStore(self.root/'events.db');self.store.initialize()
        self.eid='abcdef123456';self.rid='train-'+self.eid
        self.snapshot=self.root/(self.eid+'.jpg');self.snapshot.write_bytes(jpeg())
        self.event={'id':self.eid,'ts':100,'camera_id':'test','camera_name':'测试镜头','kind':'leave',
                    'workstation_id':1,'snapshot':'/api/alerts/'+self.eid+'/snapshot',
                    'video':'','video_status':'unavailable','perception_at_event':{'roi':[0,0,.5,1]}}
        self.store.add(self.event);self.store.publish_analysis(self.eid,{})
        self.store.queue_review(self.eid,{'decision':'dismissed'});self.store.publish_review(self.eid)
        self.store.save_feedback(self.eid);self.store.create_retraining_request(self.eid)
        self.service=AnnotationService(self.store,self.root)

    def payload(self,**overrides):
        frame=self.service.frame(self.rid)
        return {'revision':0,'status':'annotated','source':'snapshot','at':0,
                'evidence_sha256':frame['evidence_sha256'],'image_sha256':frame['image_sha256'],
                'scene_label':'normal_work','empty_scene':False,
                'boxes':[{'box':[.1,.2,.5,.8],'behavior':'normal_work'}],
                'interval':None,'note':'人工核对',**overrides}

    def test_save_reload_history_and_list_status(self):
        self.assertEqual(self.service.detail(self.rid)['revision'],0)
        saved=self.service.save(self.rid,self.payload(),'tester')
        self.assertEqual(saved['revision'],1)
        detail=self.service.detail(self.rid)
        self.assertEqual(detail['annotation']['width'],320)
        self.assertEqual(detail['annotation']['boxes'][0]['box'],[.1,.2,.5,.8])
        records=self.store.list_retraining_requests(10,self.root)
        self.assertEqual(records[0]['status'],'annotated')
        self.assertTrue(records[0]['media_availability']['available'])
        self.assertEqual(records[0]['annotation_revision'],1)
        self.service.save(self.rid,self.payload(revision=1,status='draft'),'tester')
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM sample_annotation_history').fetchone()[0],2)
        self.assertEqual(self.store.get(self.eid)['review']['decision'],'dismissed')

    def test_stale_revision_does_not_overwrite(self):
        doc=self.payload();self.service.save(self.rid,doc,'one')
        with self.assertRaises(Conflict):self.service.save(self.rid,doc,'two')
        self.assertEqual(self.service.detail(self.rid)['revision'],1)

    def test_missing_changed_and_symlink_evidence_rejected(self):
        doc=self.payload();self.snapshot.write_bytes(jpeg('blue'))
        with self.assertRaises(Conflict):self.service.save(self.rid,doc,'one')
        self.snapshot.unlink()
        with self.assertRaises(MissingEvidence):self.service.save(self.rid,doc,'one')
        other=self.root/'other.jpg';other.write_bytes(jpeg());self.snapshot.symlink_to(other)
        with self.assertRaises(MissingEvidence):self.service.frame(self.rid)

    def test_invalid_boxes_labels_and_empty_confirmation(self):
        invalid=[{'boxes':[{'box':[0,0,2,1],'behavior':'normal_work'}]},
            {'boxes':[{'box':[.5,0,.1,1],'behavior':'normal_work'}]},
            {'boxes':[{'box':[False,0,1,1],'behavior':'normal_work'}]},
            {'boxes':[{'box':[0,0,1,1],'behavior':[]}]},
            {'scene_label':[]},{'revision':True},{'empty_scene':True},
            {'boxes':[]},{'scene_label':'uncertain'},
            {'interval':{'start':0,'end':1}}, {'note':'x'*1001}, {'unexpected':1}]
        for override in invalid:
            with self.subTest(override=override),self.assertRaises(AnnotationError):
                self.service.save(self.rid,self.payload(**override),'tester')

    def test_explicit_empty_image_exports_negative_label(self):
        self.service.save(self.rid,self.payload(scene_label='post_empty',boxes=[],empty_scene=True),'tester')
        path=self.service.export();self.addCleanup(path.unlink,missing_ok=True)
        with zipfile.ZipFile(path) as archive:self.assertEqual(archive.read('labels/'+self.eid+'.txt'),b'')

    def test_draft_and_excluded_not_exported(self):
        self.service.save(self.rid,self.payload(status='draft',scene_label='uncertain',boxes=[]),'tester')
        with self.assertRaises(AnnotationError):self.service.export()
        self.service.save(self.rid,self.payload(revision=1,status='excluded',note='遮挡无法判断'),'tester')
        self.assertEqual(self.service.detail(self.rid)['status'],'excluded')
        with self.assertRaises(AnnotationError):self.service.export()

    def test_exclusion_requires_reason(self):
        with self.assertRaises(AnnotationError):self.service.save(self.rid,self.payload(status='excluded',note=' '),'tester')

    def test_yolo_coco_round_trip_dimensions_and_behavior(self):
        self.service.save(self.rid,self.payload(),'tester')
        for fmt in ('yolo','coco'):
            path=self.service.export(fmt);self.addCleanup(path.unlink,missing_ok=True)
            with zipfile.ZipFile(path) as archive:
                manifest=json.loads(archive.read('annotations.json'))
                self.assertEqual(len(manifest['samples']),1)
                self.assertEqual(manifest['split'],'unsplit')
                self.assertEqual(manifest['samples'][0]['scene_label'],'normal_work')
                self.assertNotIn('operator',manifest['samples'][0])
                Image.open(io.BytesIO(archive.read('images/'+self.eid+'.jpg'))).verify()
                if fmt=='yolo':
                    values=archive.read('labels/'+self.eid+'.txt').decode().split()
                    self.assertEqual([float(x) for x in values],[0,.3,.5,.4,.6])
                else:
                    coco=json.loads(archive.read('coco.json'))
                    for actual, expected in zip(coco['annotations'][0]['bbox'],[32,36,128,108]):
                        self.assertAlmostEqual(actual,expected)
                    self.assertEqual(coco['annotations'][0]['attributes']['behavior'],'normal_work')

    def test_export_rejects_lost_or_changed_evidence(self):
        self.service.save(self.rid,self.payload(),'tester');self.snapshot.write_bytes(jpeg('blue'))
        with self.assertRaises(MissingEvidence):self.service.export()
        self.snapshot.unlink()
        with self.assertRaises(MissingEvidence):self.service.export()

    def test_bad_request_id_and_unreviewed_event(self):
        with self.assertRaises(MissingSample):self.service.detail('../events')
        with self.store.connection() as db:db.execute("UPDATE events SET review=NULL,workflow='waiting_review' WHERE id=?",(self.eid,))
        with self.assertRaises(Conflict):self.service.save(self.rid,self.payload(),'tester')

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg required')
    def test_video_frame_and_interval_boundaries(self):
        video=self.root/(self.eid+'.mp4')
        subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=blue:size=320x180:rate=5',
                        '-t','2','-c:v','libx264','-threads','1','-pix_fmt','yuv420p',str(video)],check=True)
        with self.store.connection() as db:db.execute("UPDATE events SET video='video',video_status='ready' WHERE id=?",(self.eid,))
        frame=self.service.frame(self.rid,'video_frame',.5)
        data=self.payload(source='video_frame',at=.5,interval={'start':0,'end':1.8},
            evidence_sha256=frame['evidence_sha256'],image_sha256=frame['image_sha256'])
        self.service.save(self.rid,data,'tester')
        self.assertAlmostEqual(self.service.detail(self.rid)['media']['video_duration_seconds'],2)
        data.update(revision=1,interval={'start':0,'end':3})
        with self.assertRaises(AnnotationError):self.service.save(self.rid,data,'tester')
        with self.assertRaises(AnnotationError):self.service.frame(self.rid,'video_frame',3)
        path=self.service.export('coco');self.addCleanup(path.unlink,missing_ok=True)


try:
    import httpx
except ImportError:
    httpx=None


@unittest.skipUnless(httpx,'HTTPX required')
class AnnotationAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from fastapi import FastAPI
        self.fixture=AnnotationTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        app=FastAPI();app.include_router(build_annotation_api(lambda:self.fixture.store,self.fixture.root))
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)
        self.env=patch.dict(os.environ,{'MONITOR_REVIEW_TOKEN':'test-secret'});self.env.start();self.addCleanup(self.env.stop)
        self.auth={'Authorization':'Bearer test-secret'}

    async def test_detail_frame_save_export_and_conflict(self):
        path='/api/annotations/'+self.fixture.rid
        r=await self.client.get(path);self.assertEqual(r.status_code,200)
        r=await self.client.get(path+'/frame');self.assertEqual(r.status_code,200)
        self.assertEqual(len(r.headers['x-image-sha256']),64)
        data=self.fixture.payload()
        r=await self.client.put(path,json=data,headers=self.auth);self.assertEqual(r.status_code,200)
        r=await self.client.put(path,json=data,headers=self.auth);self.assertEqual(r.status_code,409)
        r=await self.client.get('/api/annotations/export?format=coco',headers=self.auth)
        self.assertEqual(r.status_code,200)
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:self.assertIn('coco.json',z.namelist())

    async def test_authentication_body_size_and_invalid_fields(self):
        path='/api/annotations/'+self.fixture.rid
        r=await self.client.put(path,json=self.fixture.payload());self.assertEqual(r.status_code,401)
        r=await self.client.get('/api/annotations/export');self.assertEqual(r.status_code,401)
        r=await self.client.put(path,json=self.fixture.payload(scene_label=[]),headers=self.auth);self.assertEqual(r.status_code,400)
        r=await self.client.put(path,content=b'x'*(256*1024+1),headers=self.auth);self.assertEqual(r.status_code,413)
        self.fixture.snapshot.unlink()
        r=await self.client.get(path+'/frame');self.assertEqual(r.status_code,409)
