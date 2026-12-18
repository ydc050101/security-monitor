import base64
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import ValidationError
from agent import vision
from agent.actions import execute_plan
from agent.llm import Assessment


class VisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_image_payload_and_metadata(self):
        captured = []
        def reply(request):
            captured.append(json.loads(request.content))
            return httpx.Response(200, json={'choices': [{'message': {'content': 'An empty room.'}}]})
        real = httpx.AsyncClient
        frame = {'data': base64.b64encode(b'\xff\xd8\xfffixture').decode(), 'mime_type': 'image/jpeg',
                 'source': 'event_snapshot', 'captured_at': 100}
        with patch.dict(os.environ, {'MONITOR_VISION_URL': 'http://fixture/v1/chat/completions', 'MONITOR_VISION_MODEL': 'vision'}), patch('agent.vision.httpx.AsyncClient', side_effect=lambda **kw: real(transport=httpx.MockTransport(reply), **kw)):
            result = await vision.observe(frame)
            bad = await vision.observe({**frame, 'data': base64.b64encode(b'not jpeg').decode()})
        self.assertEqual(len(captured), 1)
        self.assertTrue(captured[0]['messages'][0]['content'][0]['image_url']['url'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(result['source'], 'event_snapshot')
        self.assertNotIn('data', result)
        self.assertEqual(bad['status'], 'unavailable')

    async def test_failed_samples_cannot_claim_visual_success(self):
        with patch('agent.vision.status', return_value={'configured': True, 'model': 'fixture'}), patch('agent.vision.observe', AsyncMock(side_effect=[{'status': 'success', 'observation': 'room'}, {'status': 'unavailable'}])):
            result = await vision.perceive({'scope': 'event', 'frames': [{}, {}]})
            empty = await vision.perceive({'frames': []})
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(empty['status'], 'unavailable')

    async def test_tool_allowlist_bound_arguments_and_failure(self):
        caller = AsyncMock(side_effect=[{'camera': {'id': 'cam-01'}}, RuntimeError('secret-url')])
        actions = [{'tool': 'shell', 'reason': 'forbidden'}, {'tool': 'get_camera_status', 'reason': '检查'},
                   {'tool': 'get_camera_status', 'reason': '重复'}]
        with patch('agent.actions.call_monitor_tool', caller):
            results = await execute_plan({'id': 'abcdef123456', 'camera_id': 'cam-01'}, actions, AsyncMock())
            failed = await execute_plan({'id': 'abcdef123456', 'camera_id': 'cam-01'}, [{'tool': 'save_feedback', 'reason': '保存'}], AsyncMock())
        self.assertEqual(caller.call_args_list[0].args, ('get_camera_status', {'camera_id': 'cam-01'}))
        self.assertEqual(len(results), 1)
        self.assertEqual(failed[0]['error'], 'tool_unavailable')
        self.assertNotIn('secret', json.dumps(failed))

    async def test_current_frame_is_actually_observed_and_raw_image_not_stored(self):
        with patch('agent.actions.call_monitor_tool', AsyncMock(return_value={'scope': 'current', 'frames': [{'data': 'image'}]})), patch('agent.actions.perceive', AsyncMock(return_value={'status': 'success', 'scope': 'current', 'successful_samples': 1})) as perceive:
            results = await execute_plan({'id': 'abcdef123456', 'camera_id': 'cam-01'}, [{'tool': 'get_camera_frame', 'reason': '补看'}], AsyncMock())
        self.assertEqual(perceive.await_count, 1)
        self.assertEqual(results[0]['result']['scope'], 'current')
        self.assertNotIn('image', json.dumps(results))

    def test_model_cannot_choose_shell_or_inject_arguments(self):
        for action in ({'tool': 'shell', 'reason': 'x'}, {'tool': 'get_camera_frame', 'reason': 'x', 'arguments': {'camera_id': 'elsewhere'}}):
            with self.assertRaises(ValidationError):
                Assessment.model_validate({'summary': 'x', 'advice': 'x', 'evidence_assessment': 'incomplete', 'actions': [action]})
