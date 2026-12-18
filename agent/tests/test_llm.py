import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx
from agent.llm import assess_event, decision_schema

class LLMTests(unittest.IsolatedAsyncioTestCase):
    def test_initial_missing_evidence_requires_tool_and_final_plan_stops(self):
        first = decision_schema({'missing_evidence': ['缺少录像']})
        self.assertIn('actions', first['required'])
        self.assertEqual(first['properties']['actions']['minItems'], 1)
        final = decision_schema({'missing_evidence': ['缺少录像'], 'tool_results': [{'status': 'unavailable'}]})
        self.assertEqual(final['properties']['actions']['maxItems'], 0)

    async def request(self, response):
        transport = httpx.MockTransport(lambda req: response)
        real_client = httpx.AsyncClient
        with patch.dict(os.environ, {"MONITOR_LLM_URL": "http://local/v1/chat/completions",
                                     "MONITOR_LLM_MODEL": "fixture"}):
            with patch("agent.llm.httpx.AsyncClient",
                       side_effect=lambda **kwargs: real_client(transport=transport, **kwargs)):
                return await assess_event({"missing_evidence": ["缺少录像"]})

    async def test_valid_output_cannot_override_missing_evidence(self):
        content = json.dumps({"summary": "离岗候选", "evidence_assessment": "sufficient_for_review",
                              "advice": "请检查录像和排班。"})
        result = await self.request(httpx.Response(200, json={"choices": [{"message": {"content": content}}]}))
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["evidence_assessment"], "incomplete")

    async def test_invalid_response_uses_fallback_status(self):
        result = await self.request(httpx.Response(200, json={"choices": [{"message": {"content": "invalid"}}]}))
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("advice", result)

    async def test_auth_failure_reports_status_without_credentials(self):
        result = await self.request(httpx.Response(401, json={"error": "bad key"}))
        self.assertEqual(result["error"], "http_401")

if __name__ == "__main__":
    unittest.main()
