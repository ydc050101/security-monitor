import base64
import json
import tempfile
import unittest
from pathlib import Path

import httpx
from fastapi import FastAPI
from backend.agent_feed import build_agent_feed
from backend.event_store import EventStore


class ReviewQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory=tempfile.TemporaryDirectory();self.addCleanup(self.directory.cleanup)
        self.store=EventStore(Path(self.directory.name)/'events.db');self.store.initialize()
        for number in range(235):
            eid=f'{number:012x}'
            self.store.add({'id':eid,'ts':100+number//3,'camera_id':'cam-a' if number%2 else 'cam-b',
                            'camera_name':'东门' if number%2 else '西门','kind':'sleep' if number%2 else 'leave',
                            'snapshot':'','video':'','video_status':'expired'})
            self.store.publish_analysis(eid,{})
        self.store.add({'id':'ffffffffffff','ts':1,'camera_id':'other','kind':'leave','snapshot':'','video':'','video_status':'unavailable'})
        self.store.publish_analysis('000000000000',{})
        self.store.queue_review('000000000000',{'decision':'insufficient','operator':'private-name','note':'private-note'})
        self.store.publish_review('000000000000')
        app=FastAPI();app.include_router(build_agent_feed(lambda:self.store))
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture')
        self.addAsyncCleanup(self.client.aclose)

    async def test_every_pending_event_is_accessible_beyond_200_with_stable_ties(self):
        ids=[];cursor=None
        while True:
            params={'limit':30}
            if cursor:params['cursor']=cursor
            response=await self.client.get('/api/agent/review-queue',params=params)
            self.assertEqual(response.status_code,200);page=response.json()
            self.assertEqual(page['total'],234)
            ids.extend(e['id'] for e in page['alerts'])
            cursor=page['next_cursor']
            if not cursor:break
        self.assertEqual(len(ids),234);self.assertEqual(len(set(ids)),234)
        self.assertEqual(ids,sorted(ids))
        self.assertNotIn('000000000000',ids);self.assertNotIn('ffffffffffff',ids)

    async def test_reviewing_first_page_does_not_skip_second_page(self):
        page=(await self.client.get('/api/agent/review-queue',params={'limit':30})).json()
        for event in page['alerts']:
            self.store.queue_review(event['id'],{'decision':'insufficient'})
        second=(await self.client.get('/api/agent/review-queue',params={'limit':30,'cursor':page['next_cursor']})).json()
        self.assertEqual(second['total'],204)
        self.assertEqual(second['alerts'][0]['id'],f'{31:012x}')

    async def test_server_filters_and_invalid_cursor(self):
        page=(await self.client.get('/api/agent/review-queue',params={'search':'东门','kind':'sleep'})).json()
        self.assertEqual(page['total'],117)
        self.assertTrue(all(e['camera_id']=='cam-a' for e in page['alerts']))
        self.assertEqual((await self.client.get('/api/agent/review-queue',params={'search':"%' OR 1=1 --"})).json()['total'],0)
        for bad in ['garbage',base64.urlsafe_b64encode(json.dumps([True,'000000000001']).encode()).decode()]:
            self.assertEqual((await self.client.get('/api/agent/review-queue',params={'cursor':bad})).status_code,400)
        self.assertEqual((await self.client.get('/api/agent/review-queue',params={'limit':101})).status_code,422)

    async def test_private_review_fields_are_hidden_and_disabled_store_is_503(self):
        with self.store.connection() as db:
            db.execute("UPDATE events SET review=? WHERE id='000000000001'",(json.dumps({'decision':'insufficient','operator':'private-name','note':'private-note'}),))
        response=await self.client.get('/api/agent/review-queue')
        self.assertNotIn('private-name',response.text);self.assertNotIn('private-note',response.text)
        app=FastAPI();app.include_router(build_agent_feed(lambda:None))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
            self.assertEqual((await client.get('/api/agent/review-queue')).status_code,503)

    async def test_media_filters_check_real_files_and_keep_history_unchanged(self):
        root=Path(self.directory.name)/'alerts';root.mkdir()
        (root/'000000000001.jpg').write_bytes(b'jpeg-fixture')
        (root/'000000000002.mp4').write_bytes(b'video-fixture')
        (root/'000000000003.jpg').touch()
        (root/'000000000004.jpg').symlink_to(root/'000000000001.jpg')
        with self.store.connection() as db:
            for number in (1,3,4):db.execute("UPDATE events SET snapshot='/snapshot',video_status='ready' WHERE id=?",(f'{number:012x}',))
            db.execute("UPDATE events SET video='/video',video_status='ready' WHERE id='000000000002'")
        app=FastAPI();app.include_router(build_agent_feed(lambda:self.store,root))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
            page=(await client.get('/api/agent/review-queue',params={'media':'available','limit':1})).json()
            self.assertEqual(page['total'],2)
            self.assertEqual(page['media_counts'],{'all':234,'available':2,'missing':232,'snapshot':1,'video':1})
            self.assertEqual(page['alerts'][0]['id'],'000000000001')
            self.assertTrue(page['alerts'][0]['media_availability']['snapshot'])
            second=(await client.get('/api/agent/review-queue',params={'media':'available','cursor':page['next_cursor']})).json()
            self.assertEqual(second['alerts'][0]['id'],'000000000002')
            missing=(await client.get('/api/agent/review-queue',params={'media':'missing'})).json()
            self.assertEqual(missing['total'],232)
            self.assertTrue(all(not e['snapshot'] and not e['video'] for e in missing['alerts']))
            self.assertEqual(self.store.get('000000000003')['snapshot'],'/snapshot')
            self.assertEqual((await client.get('/api/agent/review-queue',params={'media':'invalid'})).status_code,422)
