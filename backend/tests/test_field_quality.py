import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from alerts import AlertManager
from config import NotifyConfig
from event_store import EventStore
from evaluation import evaluate, make_template, validate_dataset, build_evaluation_api
from maintenance import audit_evidence, backup, verify_backup, rehearse, maintenance_lock
from operations import EvidenceStorage, OperationsService, build_operations_api


def event(eid='abcdef123456', ts=110, kind='leave', post=1):
    return {'id':eid, 'ts':ts, 'camera_id':'cam-test', 'kind':kind, 'workstation_id':post,
            'snapshot':'', 'video':'', 'video_status':'unavailable'}


def window(label='leave', start=100, end=200, **extra):
    return {'camera_id':'cam-test', 'workstation_id':1, 'start':start, 'end':end,
            'label':label, **extra}


class EvaluationTests(unittest.TestCase):
    def test_one_to_one_duplicates_mismatch_missing_and_excluded(self):
        data={'version':1,'observations':[window(expected_at=105),window('normal',200,300),
            window('sleep',300,400),window('unknown',400,500),window('unlabelled',500,600)]}
        events=[event(ts=110),event('abcdef123457',120),event('abcdef123458',220,'sleep'),
                event('abcdef123459',450),event('abcdef123450',550)]
        result=evaluate(data,events)['summary']
        self.assertEqual((result['true_positive'],result['false_positive'],result['false_negative']),(1,2,1))
        self.assertEqual(result['precision'],1/3);self.assertEqual(result['recall'],.5)
        self.assertEqual(result['annotation_coverage'],.6)
        self.assertEqual(result['mean_trigger_delay_seconds'],5)
        self.assertIsNone(result['monitoring_coverage'])

    def test_posts_and_half_open_boundaries(self):
        result=evaluate({'version':1,'observations':[window()]},[event(ts=200),event(post=2)])
        self.assertEqual(result['summary']['false_negative'],1)
        self.assertEqual(result['summary']['false_positive'],0)

    def test_early_prediction_is_false_positive(self):
        result=evaluate({'version':1,'observations':[window(expected_at=150)]},[event(ts=120)])['summary']
        self.assertEqual((result['false_positive'],result['false_negative']),(1,1))

    def test_unknown_and_empty_denominators_never_show_perfect_accuracy(self):
        result=evaluate({'version':1,'observations':[window('unknown')]},[event()])['summary']
        self.assertIsNone(result['precision']);self.assertIsNone(result['recall'])
        self.assertIsNone(result['false_positives_per_post_hour'])

    def test_validation_overlap_types_and_nonfinite(self):
        for rows in ([window(),window(start=150)], [window(start=float('nan'))],
                     [window(start=True)], [window(workstation_id=True)], [window(label=[])],
                     [window(expected_at=200)], [window('normal',expected_at=150)]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                validate_dataset({'version':1,'observations':rows})

    def test_template_reproducible_and_never_fabricates_labels(self):
        a=make_template('2026-12-04',[('cam-test',1),('cam-test',2)])
        self.assertEqual(a,make_template('2026-12-04',[('cam-test',1),('cam-test',2)]))
        self.assertTrue(all(r['label']=='unlabelled' for r in a['observations']))
        validate_dataset(a)


class IncidentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=EventStore(Path(self.tmp.name)/'events.db');self.store.initialize()
        self.manager=AlertManager(NotifyConfig(),store=self.store)
        self.camera=type('Camera',(),{'id':'cam-test','name':'测试摄像头'})()
        self.now=time.time()
        self.clock=patch('alerts.time.time',return_value=self.now);self.clock.start();self.addCleanup(self.clock.stop)

    async def record(self, post=1, kind='leave'):
        return await self.manager.record(self.camera,kind,'test',None,{'workstation_id':post,'duration_seconds':30})

    async def test_concurrent_duplicate_triggers_share_one_event(self):
        a,b=await asyncio.gather(self.record(),self.record())
        self.assertEqual(a['id'],b['id']);self.assertEqual(len(self.manager.events),1)
        self.assertEqual(self.store.get(a['id'])['incident']['occurrences'],2)

    async def test_posts_and_types_are_independent(self):
        a=await self.record();b=await self.record(2);c=await self.record(1,'sleep')
        self.assertEqual(len({a['id'],b['id'],c['id']}),3)
        cfg=self.manager.notify;cfg.enabled=True;cfg.password='fixture';cfg.recipients=['test@example.invalid']
        self.assertTrue(self.manager._should_push('cam-test','leave',1))
        self.assertTrue(self.manager._should_push('cam-test','leave',2))
        self.assertFalse(self.manager._should_push('cam-test','leave',1))

    async def test_recovery_confirmation_short_return_merge_then_new_event(self):
        first=await self.record()
        await self.manager.incidents.observe('cam-test',[{'id':1,'state':'present'}],self.now+1)
        self.assertEqual(first['incident']['state'],'recovering')
        again=await self.record();self.assertEqual(first['id'],again['id'])
        await self.manager.incidents.observe('cam-test',[{'id':1,'state':'present'}],self.now+2)
        await self.manager.incidents.observe('cam-test',[{'id':1,'state':'present'}],self.now+8)
        self.assertEqual(self.store.get(first['id'])['incident']['state'],'recovered')
        second=await self.record();self.assertNotEqual(first['id'],second['id'])

    async def test_outage_is_interrupted_not_recovered_and_no_stitch(self):
        first=await self.record()
        await self.manager.incidents.expire(self.now+11)
        saved=self.store.get(first['id'])['incident']
        self.assertEqual(saved['state'],'interrupted');self.assertEqual(saved['ended_at'],self.now)
        self.assertNotEqual(first['id'],(await self.record())['id'])

    async def test_configuration_change_and_duty_end_are_not_recovery(self):
        first=await self.record()
        await self.manager.incidents.observe('cam-test',[{'id':1,'state':'absent'}],self.now+1,True)
        self.assertEqual(first['incident']['state'],'interrupted')
        second=await self.record()
        await self.manager.incidents.observe('cam-test',[{'id':1,'state':'off_duty'}],self.now+2)
        self.assertEqual(second['incident']['state'],'interrupted')

    async def test_review_is_preserved_during_incident_updates_and_restart(self):
        first=await self.record();eid=first['id']
        self.store.publish_analysis(eid,{'summary':'fixture'})
        self.store.queue_review(eid,{'decision':'dismissed','reason':'normal_work'});self.store.publish_review(eid)
        await self.manager.incidents.observe('cam-test',[{'id':1,'state':'absent','absent_seconds':50}],self.now+2)
        self.store.recover_incidents();saved=self.store.get(eid)
        self.assertEqual(saved['workflow'],'reviewed');self.assertEqual(saved['review']['reason'],'normal_work')
        self.assertEqual(saved['incident']['state'],'interrupted')


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);(self.root/'data'/'alerts').mkdir(parents=True)
        (self.root/'config').mkdir();(self.root/'config'/'cameras.json').write_text('{"test":"secret-fixture"}')
        self.db=self.root/'data'/'monitor-events.sqlite3';self.store=EventStore(self.db);self.store.initialize()
        self.media=self.root/'data'/'alerts'
        with sqlite3.connect(self.db.with_suffix('.graph.sqlite3')) as db:
            db.execute('CREATE TABLE fixture (value TEXT)');db.execute("INSERT INTO fixture VALUES ('checkpoint')")

    def test_audit_distinguishes_missing_empty_symlink_and_orphan(self):
        for i in range(3):
            ev=event(f'{i:012x}');ev['snapshot']='/image';self.store.add(ev)
        (self.media/'000000000001.jpg').touch()
        outside=self.root/'outside.jpg';outside.write_bytes(b'fixture')
        (self.media/'000000000002.jpg').symlink_to(outside)
        (self.media/'000000000003.jpg').write_bytes(b'orphan')
        counts=audit_evidence(self.db,self.media)['counts']
        self.assertEqual((counts['missing'],counts['empty'],counts['unsafe'],counts['orphan_files']),(1,1,1,1))
        self.assertTrue(self.store.get('000000000000')['snapshot'])

    def test_deep_audit_detects_corrupt_images_and_video(self):
        ev=event();ev.update(snapshot='/image',video='/video',video_status='ready');self.store.add(ev)
        (self.media/'abcdef123456.jpg').write_bytes(b'bad-image')
        (self.media/'abcdef123456.mp4').write_bytes(b'bad-video')
        result=audit_evidence(self.db,self.media,True)['counts']
        self.assertGreaterEqual(result['corrupt'],1)
        self.assertEqual(result['corrupt']+result['unchecked'],2)

    def test_backup_pair_checksums_and_isolated_restore(self):
        self.store.add(event())
        result=backup(self.root,self.db,self.root/'backups');directory=Path(result['backup'])
        self.assertTrue(result['graph_included']);self.assertTrue(verify_backup(directory)['consistent_offline'])
        check=rehearse(directory);self.assertTrue(check['verified'])
        self.assertEqual(self.store.get('abcdef123456')['kind'],'leave')
        self.assertEqual((directory.stat().st_mode&0o777),0o700)
        self.assertEqual(((directory/'config'/'cameras.json').stat().st_mode&0o777),0o600)
        (directory/'config'/'cameras.json').write_text('tampered')
        with self.assertRaises(ValueError):verify_backup(directory)

    def test_running_service_lock_prevents_inconsistent_backup(self):
        with maintenance_lock(self.root):
            with self.assertRaises(RuntimeError):backup(self.root,self.db,self.root/'backups')
        with maintenance_lock(self.root,True):
            with self.assertRaises(RuntimeError):
                with maintenance_lock(self.root):pass

    def test_manifest_path_traversal_rejected(self):
        result=backup(self.root,self.db,self.root/'backups');directory=Path(result['backup'])
        manifest=json.loads((directory/'manifest.json').read_text());manifest['files']['../outside']={}
        (directory/'manifest.json').write_text(json.dumps(manifest))
        with self.assertRaises(ValueError):verify_backup(directory)


try:
    import httpx
except ImportError:
    httpx=None


@unittest.skipUnless(httpx,'HTTPX required')
class FieldAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from fastapi import FastAPI
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name);self.store=EventStore(root/'events.db');self.store.initialize();self.store.add(event())
        app=FastAPI();app.include_router(build_evaluation_api(lambda:self.store,lambda:[('cam-test',1)]))
        service=OperationsService({},{},{},{},lambda:self.store,EvidenceStorage(root))
        app.include_router(build_operations_api(service))
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test');self.addAsyncCleanup(self.client.aclose)

    async def test_template_report_and_audit_endpoints(self):
        response=await self.client.get('/api/evaluation/template?day=2026-12-04')
        self.assertEqual(response.status_code,200);self.assertIn('attachment',response.headers['content-disposition'])
        response=await self.client.post('/api/evaluation/report',json={'version':1,'observations':[window()]})
        self.assertEqual(response.status_code,200);self.assertEqual(response.json()['summary']['true_positive'],1)
        response=await self.client.get('/api/operations/evidence-integrity')
        self.assertEqual(response.status_code,200);self.assertEqual(response.json()['counts']['events'],1)

    async def test_bad_labels_and_size_limit(self):
        for data in ({'version':1,'observations':[window(),window()]},{'version':1,'observations':[]},[]):
            response=await self.client.post('/api/evaluation/report',json=data)
            self.assertEqual(response.status_code,400)
        response=await self.client.post('/api/evaluation/report',content=b'x'*(2*1024*1024+1))
        self.assertEqual(response.status_code,413)
