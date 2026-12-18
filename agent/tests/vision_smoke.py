"""Real local VLM + decision LLM + MCP + A2A + LangGraph, isolated fixture only.
Run with --fixture containing frames.json, yolo.json and image.jpg. No camera or email.
"""
import argparse
import asyncio
import json
import logging
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from backend.agent_feed import build_agent_feed
from agent.tests.protocol_smoke import free_port
from agent.tests.test_flow import example


async def run(args):
    root = Path(__file__).resolve().parents[2]
    fixture = Path(args.fixture)
    frames = json.loads((fixture/'frames.json').read_text())
    yolo = json.loads((fixture/'yolo.json').read_text())
    with tempfile.TemporaryDirectory(prefix='vision-agent-smoke-') as temporary:
        scratch = Path(temporary)
        model_ports = [free_port(), free_port()]
        ports = [args.port, free_port(), free_port()]
        models, logs, servers, tasks = [], [], [], []
        try:
            for role, model, port, extra in [
                ('decision', 'models/qwen2.5-1.5b-q4.gguf', model_ports[0], []),
                ('vision', 'models/vision/SmolVLM-500M-Instruct-Q8_0.gguf', model_ports[1],
                 ['--mmproj', str(root/'models/vision/mmproj-SmolVLM-500M-Instruct-Q8_0.gguf'), '--no-mmproj-offload'])]:
                log = (scratch/f'{role}.log').open('w');logs.append(log)
                models.append(subprocess.Popen([str(root/'.local-llm/llama/llama-server'), '--model', str(root/model),
                    '--alias', role, '--host', '127.0.0.1', '--port', str(port), '--n-gpu-layers', '0',
                    '--threads', '4', '--threads-batch', '4', '--ctx-size', '4096' if role == 'decision' else '2048',
                    '--batch-size', '256', '--ubatch-size', '128', '--cache-ram', '0', '--parallel', '1', *extra],
                    cwd=root, stdout=log, stderr=subprocess.STDOUT))
            async with httpx.AsyncClient(trust_env=False) as client:
                async with asyncio.timeout(60):
                    for port in model_ports:
                        while True:
                            if any(p.poll() is not None for p in models):
                                raise RuntimeError('model exited: '+ '\n'.join(p.read_text()[-2000:] for p in scratch.glob('*.log')))
                            try:
                                r = await client.get(f'http://127.0.0.1:{port}/health')
                                if r.status_code == 200:break
                            except httpx.HTTPError:pass
                            await asyncio.sleep(.2)
            os.environ.update(MONITOR_EVENT_DB=str(scratch/'events.sqlite3'),
                MONITOR_API_URL=f'http://127.0.0.1:{ports[0]}', MONITOR_MCP_URL=f'http://127.0.0.1:{ports[1]}/mcp',
                MONITOR_A2A_URL=f'http://127.0.0.1:{ports[2]}', MONITOR_LLM_URL=f'http://127.0.0.1:{model_ports[0]}/v1/chat/completions',
                MONITOR_LLM_MODEL='decision', MONITOR_LLM_TIMEOUT='90', MONITOR_LLM_SELF_TEST='0',
                MONITOR_VISION_URL=f'http://127.0.0.1:{model_ports[1]}/v1/chat/completions', MONITOR_VISION_MODEL='vision', MONITOR_VISION_TIMEOUT='90')
            from agent import service
            from agent.interfaces import build_device_app, call_monitor_tool
            api = FastAPI();store = service.store;store.initialize()
            api.include_router(build_agent_feed(lambda:store))
            camera = {'id':'cam-test', 'name':'本地模型隔离验证', 'preview_state':'online', 'detection_state':'online',
                      'detection_mode':'fixture', 'detection_ready':True, 'detection_enabled':True,
                      'sleep_seconds':20, 'leave_seconds':20, 'workstations':[]}
            @api.get('/api/agent/cameras')
            async def cameras():return {'cameras':[camera], 'observed_at':time.time()}
            @api.get('/api/cameras')
            async def ui_cameras():return {'cameras':[]}
            @api.get('/api/agent/status')
            async def status():return {'enabled':True, 'a2a':True, **await service.health()}
            @api.get('/api/agent/evidence/{event_id}/frames')
            async def event_frames(event_id:str):return {**frames,'event_id':event_id,'camera_id':'cam-test'}
            @api.get('/api/agent/cameras/{camera_id}/frame')
            async def current(camera_id:str):return {'scope':'current','camera_id':camera_id,'frames':[{**frames['frames'][0],'source':'current_camera','captured_at':time.time()}]}
            @api.get('/api/reid/identities')
            async def reid():return {'identities':[], 'observed_at':time.time(), 'fixture_only':True}
            @api.get('/api/reid/status')
            async def reid_status():return {'enabled':False, 'ready':False,'cameras':{}}
            @api.get('/api/alerts')
            async def alerts():return {'alerts':store.list(),'agent_enabled':True,'review_enabled':False}
            @api.get('/test.jpg')
            async def evidence():return FileResponse(fixture/'image.jpg')
            @api.get('/')
            async def page():return HTMLResponse((root/'frontend/index.html').read_text().replace('多路摄像头 · 低延迟直连','视觉 Agent 隔离验证 · Ultralytics bus 样本'))
            api.mount('/',StaticFiles(directory=root/'frontend'))
            for app,port in ((api,ports[0]),(service.app,ports[1]),(build_device_app(),ports[2])):
                server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='error',access_log=False,timeout_graceful_shutdown=3))
                servers.append(server);tasks.append(asyncio.create_task(server.serve()))
            async with asyncio.timeout(20):
                while not all(server.started for server in servers):await asyncio.sleep(.1)
            event=example('abcdef123459', camera_name=camera['name'],video='',video_status='unavailable',
                          source_at_event={'state':'fixture','mode':'offline_sample'},perception_at_event=yolo)
            store.add(event)
            async with asyncio.timeout(240):
                while store.get(event['id'])['workflow']!='waiting_review':await asyncio.sleep(.2)
            saved=store.get(event['id']);analysis=saved['analysis']
            assert analysis['vision']['successful_samples']>=1,analysis
            assert analysis['llm']['status']=='success',analysis
            # Independently verify actual MCP image transport even if model chooses no additional frame.
            delivered=await call_monitor_tool('get_camera_frame',{'camera_id':'cam-test'})
            assert delivered['scope']=='current' and delivered['frames'][0]['data']
            report={'result':'passed','fixture_only':True,'camera_connections':0,'email_sent':0,
                    'sample':'Ultralytics bus.jpg; offline YOLO inference, synthetic candidate event',
                    'yolo':yolo, 'workflow':saved['workflow'], 'analysis':analysis,
                    'flow':store.flow(event_id=event['id']),
                    'real_models':['SmolVLM-500M-Instruct-Q8_0','Qwen2.5-1.5B-Instruct-Q4_K_M'],
                    'mcp_image_transport':'passed','production_started':False,
                    'accuracy_evaluation':False,'url':f'http://127.0.0.1:{ports[0]}'}
            if args.report:Path(args.report).write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
            print(json.dumps({'result':'passed','vision':analysis['vision'],'llm':analysis['llm'],
                              'model_selected_tools':[r['tool'] for r in analysis['tool_results']], 'url':report['url']},ensure_ascii=False),flush=True)
            if args.serve:await asyncio.Event().wait()
        finally:
            for server in servers:server.should_exit=True
            if tasks:await asyncio.gather(*tasks,return_exceptions=True)
            for process in models:
                if process.poll() is None:process.terminate()
            for process in models:
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:process.kill();process.wait()
            for log in logs:log.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--fixture',required=True);parser.add_argument('--report')
    parser.add_argument('--port',type=int,default=18084);parser.add_argument('--serve',action='store_true')
    logging.basicConfig(level=logging.ERROR)
    asyncio.run(run(parser.parse_args()))
