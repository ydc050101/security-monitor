import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from langgraph.checkpoint.memory import InMemorySaver

from backend.agent_feed import build_agent_feed
from backend.event_store import EventStore
from agent.workflow import build_graph, process_job


def example(event_id="abcdef123456", **overrides):
    return {"id": event_id, "ts": time.time(), "camera_id": "cam-test", "kind": "leave",
            "message": "测试离岗候选", "snapshot": "/test.jpg", "video": "/test.mp4",
            "video_status": "ready", "duration_seconds": 30, "threshold_seconds": 20,
            "source_at_event": {"state": "online", "mode": "rtsp"}, **overrides}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = EventStore(Path(self.directory.name) / "events.sqlite3")
        self.store.initialize()
        self.store.add(example())

    def test_flow_is_durable_ordered_and_idempotent(self):
        self.store.add(example())
        self.store.append_flow("abcdef123456", "feedback", "completed", "已保存", "feedback")
        self.store.append_flow("abcdef123456", "feedback", "completed", "已保存", "feedback")
        reopened = EventStore(self.store.path)
        reopened.initialize()
        rows = reopened.flow()
        self.assertEqual(len(rows), 2)
        self.assertEqual(reopened.flow(rows[0]["seq"]), [rows[1]])
        self.assertEqual(reopened.flow(event_id="unknown"), [])

    def test_retained_evidence_jobs_precede_expired_backlog(self):
        self.store.add(example('111111111111',ts=time.time()-10000,snapshot='',video='',video_status='expired'))
        job=self.store.next_job()
        self.assertEqual(job['id'],'abcdef123456')
        self.store.publish_analysis('abcdef123456',{})
        self.store.queue_review('abcdef123456',{'decision':'insufficient'})
        self.assertEqual(self.store.next_job()['workflow'],'review_queued')
        self.store.publish_review('abcdef123456')
        self.assertEqual(self.store.next_job()['id'],'111111111111')

    def test_real_files_take_priority_over_old_dangling_urls_without_mutation(self):
        root=Path(self.directory.name)/'alerts';root.mkdir()
        self.store.add(example('111111111111',ts=time.time()-10000))
        self.store.add(example('222222222222',ts=time.time()-50))
        (root/'222222222222.jpg').write_bytes(b'jpeg-fixture')
        self.assertEqual(self.store.next_job(root)['id'],'222222222222')
        # Old records and their evidence references remain untouched.
        old=self.store.get('111111111111')
        self.assertEqual(old['workflow'],'queued')
        self.assertEqual(old['snapshot'],'/test.jpg')
        self.store.publish_analysis('222222222222',{})
        self.assertEqual(self.store.next_job(root)['id'],'111111111111')
        self.store.publish_analysis('abcdef123456',{})
        self.store.queue_review('abcdef123456',{'decision':'insufficient'})
        self.assertEqual(self.store.next_job(root)['workflow'],'review_queued')

    def test_symlink_empty_files_and_pending_recording_are_not_ready_evidence(self):
        root=Path(self.directory.name)/'alerts';root.mkdir()
        self.store.add(example('111111111111',ts=time.time()-10000))
        self.store.add(example('222222222222',ts=time.time()-50))
        self.store.add(example('333333333333',ts=time.time()-30,video_status='pending'))
        (root/'111111111111.jpg').touch()
        (root/'222222222222.mp4').write_bytes(b'video-fixture')
        (root/'111111111111.mp4').symlink_to(root/'222222222222.mp4')
        (root/'333333333333.jpg').write_bytes(b'jpeg-fixture')
        self.assertEqual(self.store.next_job(root)['id'],'222222222222')

    def test_training_requires_review_feedback_and_evidence(self):
        self.assertFalse(self.store.create_retraining_request("abcdef123456")["eligible"])
        self.store.publish_analysis("abcdef123456", {})
        self.store.queue_review("abcdef123456", {"decision": "dismissed", "operator": "private"})
        with self.assertRaises(ValueError):
            self.store.create_retraining_request("abcdef123456")
        receipt = self.store.save_feedback("abcdef123456")
        self.assertNotIn("operator", receipt["review"])
        first = self.store.create_retraining_request("abcdef123456")
        self.assertEqual(self.store.create_retraining_request("abcdef123456"), first)
        self.assertEqual(len(self.store.list_retraining_requests()), 1)
        self.store.expire_evidence("abcdef123456")
        expired = self.store.list_retraining_requests()[0]
        self.assertEqual(expired["status"], "evidence_expired")
        self.assertEqual(expired["payload"]["snapshot"], "")

    def test_insufficient_or_expired_evidence_is_excluded(self):
        self.store.publish_analysis("abcdef123456", {})
        self.store.queue_review("abcdef123456", {"decision": "insufficient"})
        self.store.save_feedback("abcdef123456")
        self.assertFalse(self.store.create_retraining_request("abcdef123456")["eligible"])
        self.store.add(example("abcdef123457"))
        self.store.publish_analysis("abcdef123457", {})
        self.store.queue_review("abcdef123457", {"decision": "confirmed"})
        self.store.expire_evidence("abcdef123457")
        self.store.save_feedback("abcdef123457")
        self.assertFalse(self.store.create_retraining_request("abcdef123457")["eligible"])


class GraphTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupt_resume_emits_real_stages_and_degradation(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EventStore(Path(directory) / "events.sqlite3")
            store.initialize()
            event = example()
            store.add(event)
            camera = {"camera": {"detection_state": "online", "detection_ready": True}}

            async def child(path, skill, arguments):
                if path == "detection":
                    return {"threshold_seconds": 20}
                if path == "feedback":
                    return {"receipt": store.save_feedback(event["id"])}
                if path == "training":
                    return store.create_retraining_request(event["id"])
                return {"event_id": event["id"]}

            with patch("agent.workflow.collect_evidence", AsyncMock(return_value=(event, camera))), \
                 patch("agent.workflow.request_child", side_effect=child), \
                 patch("agent.workflow.assess_event", AsyncMock(return_value={"status": "not_configured"})):
                graph = build_graph(InMemorySaver(), store)
                await process_job(store, graph, event["id"], "queued")
                self.assertEqual(store.get(event["id"])["workflow"], "waiting_review")
                self.assertFalse(store.list_retraining_requests())
                store.queue_review(event["id"], {"decision": "confirmed"})
                await process_job(store, graph, event["id"], "review_queued")
                self.assertEqual(store.get(event["id"])["workflow"], "reviewed")
                self.assertEqual(len(store.list_retraining_requests()), 1)
                self.assertEqual({row["stage"] for row in store.flow()},
                                 {"perception", "analysis", "alarm", "communication", "feedback", "retraining"})

            event = example("abcdef123457")
            store.add(event)
            with patch("agent.workflow.collect_evidence", AsyncMock(return_value=(event, camera))), \
                 patch("agent.workflow.request_child", AsyncMock(side_effect=httpx.ConnectError("offline"))), \
                 patch("agent.workflow.assess_event", AsyncMock(return_value={"status": "not_configured"})):
                await process_job(store, build_graph(InMemorySaver(), store), event["id"], "queued")
                self.assertEqual(store.get(event["id"])["workflow"], "waiting_review")
                self.assertTrue(any(row["status"] == "unavailable" for row in store.flow(event_id=event["id"])))

    async def test_feed_api_filters_and_hides_private_review(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EventStore(Path(directory) / "events.sqlite3")
            store.initialize()
            store.add(example())
            store.publish_analysis("abcdef123456", {})
            store.queue_review("abcdef123456", {"decision": "confirmed", "operator": "private", "note": "private"})
            app = FastAPI()
            app.include_router(build_agent_feed(lambda: store))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                self.assertEqual((await client.get("/api/agent/flow?after=-1")).status_code, 422)
                self.assertEqual((await client.get("/api/agent/flow?event_id=missing")).json()["entries"], [])
                result = (await client.get("/api/agent/events/abcdef123456")).json()["alert"]
                self.assertEqual(result["review"], {"decision": "confirmed"})
                self.assertEqual((await client.get("/api/agent/events/missing")).status_code, 404)

    async def test_visual_plan_executes_once_and_final_decision_uses_tool_results(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EventStore(Path(directory) / 'events.sqlite3');store.initialize()
            event = example();store.add(event)
            camera = {'camera': {'detection_state': 'online', 'detection_ready': True}}
            visual = {'status': 'success', 'successful_samples': 1, 'sample_count': 1,
                      'observations': [{'status': 'success', 'source': 'event_snapshot', 'observation': 'A room.'}]}
            decision = {'status': 'success', 'summary': '候选待复核', 'advice': '核查岗位',
                        'evidence_assessment': 'incomplete', 'actions': [{'tool': 'get_camera_status', 'reason': '检查当前视频源'}]}
            model = AsyncMock(side_effect=[decision, decision])
            executor = AsyncMock(return_value={'camera': {'detection_state': 'online'}, 'observed_at': 200})
            with patch('agent.workflow.collect_evidence', AsyncMock(return_value=(event,camera))), \
                 patch('agent.workflow.request_child', AsyncMock(return_value={'threshold_seconds': 20})), \
                 patch('agent.workflow.inspect_visual', AsyncMock(return_value={'vision': visual})), \
                 patch('agent.workflow.assess_event', model), \
                 patch('agent.actions.call_monitor_tool', executor):
                graph = build_graph(InMemorySaver(),store)
                await process_job(store,graph,event['id'],'queued')
            self.assertEqual(model.await_count,2)
            self.assertEqual(executor.await_count,1)
            self.assertEqual(model.call_args_list[1].args[0]['tool_results'][0]['result']['observed_at'],200)
            saved = store.get(event['id'])
            self.assertEqual(saved['workflow'],'waiting_review')
            self.assertEqual(saved['analysis']['decision']['actions'],[])
            self.assertEqual(saved['analysis']['tool_results'][0]['status'],'completed')
            self.assertEqual(saved['analysis']['vision']['successful_samples'],1)


if __name__ == "__main__":
    unittest.main()
