"""真实 HTTP MCP/A2A/LangGraph 隔离联调，无摄像头和邮件。"""
import argparse
import asyncio
import json
import logging
import os
import socket
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.agent_feed import build_agent_feed
from backend.event_store import EventStore
from agent.tests.test_flow import example


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


async def run(args):
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix='monitor-agent-smoke-') as directory:
        api_port, mcp_port, a2a_port = args.port, free_port(), free_port()
        os.environ.update(MONITOR_EVENT_DB=str(Path(directory) / 'events.sqlite3'),
                          MONITOR_API_URL=f'http://127.0.0.1:{api_port}',
                          MONITOR_MCP_URL=f'http://127.0.0.1:{mcp_port}/mcp',
                          MONITOR_A2A_URL=f'http://127.0.0.1:{a2a_port}')
        os.environ.pop('MONITOR_LLM_URL', None)
        os.environ.pop('MONITOR_LLM_MODEL', None)
        from agent import service
        from agent.interfaces import build_device_app, request_child, call_monitor_tool
        store = service.store
        store.initialize()
        api = FastAPI()
        api.include_router(build_agent_feed(lambda: store))
        cameras = [{'id': 'cam-test', 'name': '隔离测试摄像头', 'preview_state': 'online',
                    'detection_state': 'online', 'detection_mode': 'rtsp', 'detection_ready': True,
                    'detection_enabled': True, 'sleep_seconds': 20, 'leave_seconds': 20, 'workstations': []}]

        @api.get('/api/agent/cameras')
        async def readings():
            return {'observed_at': time.time(), 'cameras': cameras}

        @api.get('/api/cameras')
        async def ui_cameras():
            return {'cameras': []}

        @api.get('/api/agent/status')
        async def status():
            return {'enabled': True, **await service.health(), 'a2a': True}

        @api.get('/api/alerts')
        async def alerts():
            return {'alerts': store.list(), 'agent_enabled': True, 'review_enabled': True}

        @api.post('/api/alerts/{event_id}/review', status_code=202)
        async def review(event_id: str, data: dict):
            if data.get('decision') not in ('confirmed', 'dismissed', 'insufficient'):
                raise HTTPException(422)
            if not store.queue_review(event_id, {'decision': data['decision']}):
                raise HTTPException(409)
            return {'workflow': 'review_queued'}

        @api.get('/test.jpg')
        async def test_evidence():
            # Small SVG is generated fixture data, not camera evidence.
            return Response('<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360"><rect width="640" height="360" fill="#182832"/><text x="30" y="180" fill="white">PROTOCOL TEST FIXTURE - NO CAMERA DATA</text></svg>', media_type='image/svg+xml')

        @api.get('/')
        async def page():
            html = (root / 'frontend/index.html').read_text()
            return HTMLResponse(html.replace('多路摄像头 · 低延迟直连', '协议隔离联调 · 测试事件'))

        api.mount('/', StaticFiles(directory=root / 'frontend'))
        servers = [uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                log_level='error', access_log=False))
                   for app, port in ((api, api_port), (service.app, mcp_port), (build_device_app(), a2a_port))]
        tasks = [asyncio.create_task(server.serve()) for server in servers]
        try:
            async with asyncio.timeout(15):
                while not all(server.started for server in servers):
                    if any(task.done() for task in tasks):
                        raise RuntimeError('Fixture startup failed')
                    await asyncio.sleep(.1)
            async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{api_port}', trust_env=False) as client:
                async def wait_workflow(event_id, workflow):
                    async with asyncio.timeout(30):
                        while store.get(event_id)['workflow'] != workflow:
                            await asyncio.sleep(.1)

                tool_names = []
                from mcp import ClientSession
                from mcp.client.streamable_http import streamable_http_client
                async with streamable_http_client(os.environ['MONITOR_MCP_URL']) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tool_names = [tool.name for tool in (await session.list_tools()).tools]
                assert {'save_feedback', 'create_retraining_request', 'get_agent_flow'} <= set(tool_names)
                for event_id, decision in [('abcdef123456', 'confirmed'), ('abcdef123457', 'insufficient')]:
                    store.add(example(event_id, video='', video_status='unavailable'))
                    await wait_workflow(event_id, 'waiting_review')
                    assert store.flow(event_id=event_id)
                    response = await client.post(f'/api/alerts/{event_id}/review', json={'decision': decision})
                    assert response.status_code == 202
                    await wait_workflow(event_id, 'reviewed')
                requests = (await client.get('/api/agent/retraining-requests')).json()['requests']
                assert len(requests) == 1 and requests[0]['event_id'] == 'abcdef123456'
                assert requests[0]['status'] == 'pending_annotation'
                rows = store.flow()
                assert {row['stage'] for row in rows} == {'perception', 'analysis', 'alarm', 'communication', 'feedback', 'retraining'}
                assert not any(row['status'] == 'unavailable' for row in rows), rows
                # All five Agent Cards and task artifacts through real HTTP.
                cards = []
                for path in ('', '/detection', '/alerts', '/feedback', '/training'):
                    r = await client.get(os.environ['MONITOR_A2A_URL'] + path + '/.well-known/agent-card.json')
                    assert r.status_code == 200
                    cards.append(r.json()['name'])
                result = await request_child('training', 'prepare_retraining', {'event_id': 'abcdef123456'})
                assert result['request_id'] == requests[0]['id']
                assert len(store.list_retraining_requests()) == 1
                # SSE resumes strictly after Last-Event-ID.
                cursor = rows[-2]['seq']
                async with client.stream('GET', '/api/agent/flow/stream', headers={'Last-Event-ID': str(cursor)}) as response:
                    async with asyncio.timeout(5):
                        async for line in response.aiter_lines():
                            if line.startswith('data: ') and '"seq"' in line:
                                assert json.loads(line[6:])['seq'] > cursor
                                break
                # Restart the actual worker and checkpoint saver before resuming a waiting review.
                store.add(example('abcdef123458', video='', video_status='unavailable'))
                await wait_workflow('abcdef123458', 'waiting_review')
                servers[1].should_exit = True
                await tasks[1]
                # Recreate service objects as a new process would; MCP session
                # managers intentionally cannot be started twice.
                import importlib
                importlib.reload(service)
                servers[1] = uvicorn.Server(uvicorn.Config(service.app, host='127.0.0.1', port=mcp_port, log_level='error', access_log=False))
                tasks[1] = asyncio.create_task(servers[1].serve())
                async with asyncio.timeout(10):
                    while not servers[1].started:
                        await asyncio.sleep(.1)
                store.queue_review('abcdef123458', {'decision': 'dismissed'})
                await wait_workflow('abcdef123458', 'reviewed')
                assert len(store.list_retraining_requests()) == 2
                report = {'result': 'passed', 'fixture_only': True, 'camera_connections': 0, 'email_sent': 0,
                          'mcp_tools': tool_names, 'a2a_agents': cards, 'stages': sorted({r['stage'] for r in rows}),
                          'checks': ['real MCP tool calls', 'five A2A Agent Cards and task artifacts',
                                     'LangGraph interrupt and review resume', 'SSE Last-Event-ID replay',
                                     'SQLite feedback persistence', 'idempotent retraining request',
                                     'insufficient evidence excluded', 'worker restart and checkpoint recovery'],
                          'flow_rows': len(store.flow()), 'url': f'http://127.0.0.1:{api_port}'}
                if args.report:
                    Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2))
                print(json.dumps(report, ensure_ascii=False), flush=True)
                if args.serve:
                    await asyncio.Event().wait()
        finally:
            for server in servers:
                server.should_exit = True
            await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=18080)
    parser.add_argument('--serve', action='store_true')
    parser.add_argument('--report')
    logging.basicConfig(level=logging.ERROR)
    asyncio.run(run(parser.parse_args()))
