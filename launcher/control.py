#!/usr/bin/env python3
"""Local launch console and user-systemd lifecycle. Never runs camera code itself."""
from __future__ import annotations
import argparse
import concurrent.futures
import functools
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'launcher/web'
UNIT = 'vision-monitor.service'
PANEL_UNIT = 'vision-monitor-launcher.service'
PANEL_PORT = 18760
PANEL_URL = f'http://127.0.0.1:{PANEL_PORT}'
TOKEN = secrets.token_urlsafe(32)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

def run(args, timeout=10):
    return subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=timeout)

def redact(value):
    value = re.sub(r'(?i)(rtsps?|https?)://[^\s<>"\']+', lambda m: re.sub(r'//[^/@\s]+@', '//***@', m.group(0)).split('?')[0], str(value))
    value = re.sub(r'(?i)(\b(?:api[_-]?key|password|token|secret|authorization|MONITOR_REVIEW_TOKEN)\b\s*[:=]\s*)[^\s,;]+', r'\1***', value)
    return re.sub(r'(?i)Bearer\s+\S+', 'Bearer ***', value)

def systemd_state(unit=UNIT):
    try:
        r=run(['systemctl','--user','show',unit,'-p','LoadState','-p','ActiveState','-p','SubState','-p','MainPID'],3)
        return dict(line.split('=',1) for line in r.stdout.splitlines() if '=' in line)
    except (OSError,subprocess.TimeoutExpired): return {'LoadState':'unknown','ActiveState':'unknown'}

_config_cache = (None, None)
def settings():
    global _config_cache
    path=ROOT/'.env'
    stamp=path.stat().st_mtime_ns if path.exists() else 0
    if _config_cache[0]==stamp:return dict(_config_cache[1])
    keys=['HOST','PORT','AGENT_MCP_PORT','AGENT_A2A_PORT','MONITOR_LOCAL_LLM','MONITOR_LOCAL_VISION','MONITOR_AGENT_ENABLED','AGENT_PYTHON','PYTHON']
    code='import os,json;print(json.dumps({k:os.environ.get(k,"") for k in '+repr(keys)+'}))'
    result=run(['/bin/bash','-c','set -a; if [[ -f "$1" ]]; then source "$1"; fi; exec /usr/bin/python3 -c "$2"','monitor-config',str(path),code],5)
    if result.returncode:raise ValueError('项目配置加载失败，请检查 .env 的格式。')
    try:cfg=json.loads(result.stdout)
    except ValueError:raise ValueError('项目配置包含额外输出，无法读取启动设置。')
    for key,default in [('PORT',8000),('AGENT_MCP_PORT',8001),('AGENT_A2A_PORT',8002)]:
        cfg[key]=int(cfg[key] or default)
        if not 1<=cfg[key]<=65535:raise ValueError('服务端口必须位于 1–65535。')
    cfg['HOST']=cfg['HOST'] or '0.0.0.0'
    _config_cache=(stamp,cfg)
    return dict(cfg)

def backend_url(cfg):
    host=cfg['HOST'];host='127.0.0.1' if host in ('0.0.0.0','::','') else host
    if ':' in host:host=f'[{host}]'
    return f'http://{host}:{cfg["PORT"]}'

def fetch_json(url,timeout=1):
    try:
        with OPENER.open(url,timeout=timeout) as r:return json.loads(r.read(2_000_000))
    except (OSError,ValueError,urllib.error.URLError):return None

def project_processes():
    """Same bounded identity scope as stop.sh, read-only; no command strings leave here."""
    found=[]
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():continue
        try:
            if proc.stat().st_uid!=os.getuid() or (proc/'cwd').resolve() not in (ROOT,ROOT/'backend'):continue
            args=(proc/'cmdline').read_bytes().decode(errors='replace').split('\0')
            if not args or not args[0]:continue
            script=len(args)>1 and Path(args[0]).name in ('bash','sh') and Path(args[1]).name in ('run.sh','run-with-agent.sh')
            backend='app.py' in args and Path(args[0]).name.startswith('python')
            agent=any(a in ('agent.service:app','agent.device_service:app','app:app','backend.app:app') for a in args)
            model=(proc/'exe').resolve()==ROOT/'.local-llm/llama/llama-server'
            if script or backend or agent or model:found.append(int(proc.name))
        except (OSError,ValueError):pass
    return found

class CancelledStart(Exception):
    pass

class Manager:
    def __init__(self):
        self.lock=threading.Lock();self.cache_lock=threading.Lock();self.cache_at=0;self.cached=None
        self.operation={'action':'','phase':'idle','message':'等待操作','started':None,'finished':None,'error':False}
        self.history=[];self.checks=[];self.cancel=threading.Event()
    def note(self,message,phase='running',error=False):
        with self.lock:
            self.operation.update(phase=phase,message=message,error=error)
            self.history.append({'ts':time.time(),'message':message,'error':error})
            self.history=self.history[-60:]
    def status(self):
        with self.cache_lock:
            if self.cached and time.monotonic()-self.cache_at<1.5:return self.cached
            try:
                cfg=settings();enabled=cfg['MONITOR_AGENT_ENABLED']!='0';base=backend_url(cfg)
                urls=[base+'/api/cameras',f'http://127.0.0.1:{cfg["AGENT_MCP_PORT"]}/health',f'http://127.0.0.1:{cfg["AGENT_A2A_PORT"]}/.well-known/agent-card.json','http://127.0.0.1:11434/health','http://127.0.0.1:11435/health']
                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:data=list(pool.map(fetch_json,urls))
                cameras,worker,card,llm,vision=data
                api=bool(isinstance(cameras,dict) and isinstance(cameras.get('cameras'),list))
                worker_ok=bool(isinstance(worker,dict) and worker.get('worker')=='running')
                a2a=bool(isinstance(card,dict) and card.get('skills'))
                llm_info=(worker or {}).get('llm') or {};vision_info=(worker or {}).get('vision') or {}
                services=[
                  {'id':'backend','title':'监控服务','subtitle':'视频接入 · YOLO 检测','port':cfg['PORT'],'ready':api,'enabled':True},
                  {'id':'mcp','title':'协作引擎','subtitle':'LangGraph · MCP','port':cfg['AGENT_MCP_PORT'],'ready':worker_ok,'enabled':enabled},
                  {'id':'a2a','title':'Agent 通信','subtitle':'A2A 任务协作','port':cfg['AGENT_A2A_PORT'],'ready':a2a,'enabled':enabled},
                  {'id':'llm','title':'本地语言模型','subtitle':'Qwen · 事件研判','port':11434,'ready':bool(llm and llm.get('status')=='ok'),'enabled':enabled and cfg['MONITOR_LOCAL_LLM']=='1'},
                  {'id':'vision','title':'本地视觉模型','subtitle':'SmolVLM · 画面理解','port':11435,'ready':bool(vision and vision.get('status')=='ok'),'enabled':enabled and cfg['MONITOR_LOCAL_VISION']=='1'},
                ]
                managed=systemd_state();pids=project_processes();active=managed.get('ActiveState') in ('active','activating','deactivating')
                ready=all(s['ready'] for s in services if s['enabled']);any_up=bool(pids or any(s['ready'] for s in services if s['enabled']))
                core_ready=all(s['ready'] for s in services if s['enabled'] and s['id'] in ('backend','mcp','a2a'))
                foreign=any_up and not pids and not active
                if foreign:state='conflict'
                elif ready:state='ready'
                elif core_ready:state='degraded'
                elif active or any_up:state='partial'
                else:state='stopped'
                snapshot={'state':state,'url':base,'services':services,'managed':active,'unit_state':managed.get('ActiveState'),'external':bool(pids) and not active,'camera_count':len(cameras.get('cameras',[])) if api else None,'error':'检测到服务端口有响应，但未找到本项目进程。请检查端口占用。' if foreign else None}
            except Exception:
                snapshot={'state':'error','url':'http://127.0.0.1:8000','services':[],'managed':False,'external':False,'error':'无法读取项目配置或服务状态，请运行环境检查。'}
            self.cache_at=time.monotonic();self.cached=snapshot
            return snapshot
    def public(self):
        snapshot=dict(self.status())
        with self.lock:snapshot.update(operation=dict(self.operation),history=list(self.history),checks=list(self.checks))
        return snapshot
    def doctor(self):
        cfg=settings();checks=[]
        def add(name,ok,detail,required=True):checks.append({'name':name,'ok':bool(ok),'detail':detail,'required':required})
        r=run(['systemctl','--user','is-system-running'],5)
        add('系统托管',r.stdout.strip() in ('running','degraded'),'用户级 systemd 可用' if r.stdout.strip() in ('running','degraded') else '无法连接用户级 systemd')
        add('视频运行程序',shutil.which('ffmpeg'),'FFmpeg 已安装' if shutil.which('ffmpeg') else '未找到 FFmpeg')
        candidates=[cfg.get('PYTHON'),str(ROOT/'.venv/bin/python'),str(ROOT/'backend/.venv/bin/python'),str(Path.home()/'Desktop/11/venv/bin/python'),shutil.which('python3')]
        python_path=None
        for candidate in dict.fromkeys(x for x in candidates if x):
            if not Path(candidate).is_file():continue
            try:
                r=run([candidate,'-B','-c','import sys; sys.path.insert(0,"backend"); from torch_runtime import load_torch; load_torch(); import fastapi,uvicorn,cv2,ultralytics'],25)
                if r.returncode==0:python_path=candidate;break
            except (OSError,subprocess.TimeoutExpired):pass
        add('检测运行环境',python_path,python_path or '未找到具备 FastAPI、OpenCV、Ultralytics 的 Python')
        enabled=cfg['MONITOR_AGENT_ENABLED']!='0'
        if enabled:
            agent=Path(cfg.get('AGENT_PYTHON') or '.agent-venv/bin/python');agent=agent if agent.is_absolute() else ROOT/agent
            try:ok=agent.is_file() and run([str(agent),'-B','-c','import langgraph,mcp,a2a,uvicorn'],20).returncode==0
            except (OSError,subprocess.TimeoutExpired):ok=False
            add('Agent 运行环境',ok,'LangGraph / MCP / A2A 已安装' if ok else 'Agent 依赖不可用')
        for key,name,files in [('MONITOR_LOCAL_LLM','本地语言模型',['.local-llm/llama/llama-server','models/qwen2.5-1.5b-q4.gguf']),('MONITOR_LOCAL_VISION','本地视觉模型',['.local-llm/llama/llama-server','models/vision/SmolVLM-500M-Instruct-Q8_0.gguf','models/vision/mmproj-SmolVLM-500M-Instruct-Q8_0.gguf'])]:
            if enabled and cfg[key]=='1':
                ok=all((ROOT/f).is_file() and (ROOT/f).stat().st_size>0 for f in files);add(name,ok,'本地运行文件齐全' if ok else '运行程序或模型缺失，将按现有脚本降级',False)
        add('启动入口',(ROOT/'run.sh').is_file() and os.access(ROOT/'run.sh',os.X_OK),'原有一体化启动脚本')
        ports=[cfg['PORT']]+([cfg['AGENT_MCP_PORT'],cfg['AGENT_A2A_PORT']] if enabled else [])
        add('端口规划',len(set(ports))==len(ports), ' / '.join(map(str,ports)))
        with self.lock:self.checks=checks
        return all(c['ok'] for c in checks if c['required'])
    def submit(self,action):
        if action not in ('start','stop','restart','doctor'):raise ValueError('不支持的操作')
        with self.lock:
            if self.operation['phase'] in ('running','checking','starting','stopping'):
                if action=='stop' and self.operation['action'] in ('start','restart'):
                    self.cancel.set();self.operation['message']='正在取消启动，随后停止本项目服务…';return True
                return False
            self.cancel.clear()
            self.operation={'action':action,'phase':'running','message':'已接收操作','started':time.time(),'finished':None,'error':False}
        threading.Thread(target=self.perform,args=(action,),daemon=True).start();return True
    def perform(self,action):
        try:
            if action=='doctor':
                self.note('正在检查运行环境与本地模型…','checking')
                if not self.doctor():raise RuntimeError('环境检查发现必需项缺失，请查看检查结果。')
                self.note('环境检查通过。','done')
            else:
                if action in ('stop','restart'):self.stop()
                if action in ('start','restart'):self.start()
                if action=='stop':self.note('整套系统已停止。','done')
        except CancelledStart:
            try:self.stop();self.note('已取消启动，整套系统已停止。','done')
            except Exception as exc:self.note(redact(str(exc))[:300],'failed',True)
        except Exception as exc:self.note(redact(str(exc))[:300],'failed',True)
        finally:
            with self.lock:self.operation['finished']=time.time()
            self.cache_at=0
    def start(self):
        if self.cancel.is_set():raise CancelledStart()
        self.cache_at=0;snapshot=self.status()
        if snapshot['state'] in ('ready','degraded'):
            self.note('检测到现有系统已就绪，可直接进入工作台。','done');return
        if snapshot['external']:
            raise RuntimeError('检测到原有方式启动的进程。请使用“重启系统”接管，避免重复启动。')
        self.note('检查运行环境与依赖…','checking')
        if not self.doctor():raise RuntimeError('必需环境检查未通过，请展开检查结果。')
        if self.cancel.is_set():raise CancelledStart()
        cfg=settings()
        ports=[(cfg['HOST'],cfg['PORT'])]
        if cfg['MONITOR_AGENT_ENABLED']!='0':ports += [('127.0.0.1',cfg['AGENT_MCP_PORT']),('127.0.0.1',cfg['AGENT_A2A_PORT'])]
        # Recheck listeners immediately before starting. Never stop an unrelated service.
        for host,port in ports:
            with socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET,socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                try:sock.bind((host,port))
                except OSError:raise RuntimeError(f'端口 {port} 已被占用，请查看服务状态。')
        # Inactive units may have been garbage-collected by systemd. Resetting
        # such a unit reports "not loaded" even though start can load its file.
        # Only failed units need their restart-limit counters cleared.
        if systemd_state().get('ActiveState')=='failed':
            r=run(['systemctl','--user','reset-failed',UNIT],8)
            if r.returncode:raise RuntimeError('无法重置托管服务状态，请查看运行日志。')
        r=run(['systemctl','--user','start','--no-block',UNIT],8)
        if r.returncode:raise RuntimeError('系统托管启动失败，请重新安装启动入口或查看日志。')
        self.note('服务已交给系统托管，正在加载本地模型与检测环境…','starting')
        deadline=time.monotonic()+180;last=''
        while time.monotonic()<deadline:
            if self.cancel.is_set():raise CancelledStart()
            self.cache_at=0;snapshot=self.status()
            if snapshot['state'] in ('ready','degraded'):
                self.note('所有启用的服务已就绪，可以进入工作台。' if snapshot['state']=='ready' else '核心服务已就绪，部分本地模型不可用；可进入工作台查看降级状态。','done');return
            state=systemd_state()
            if state.get('ActiveState')=='failed':raise RuntimeError('服务启动失败，请查看运行日志。')
            waiting='、'.join(s['title'] for s in snapshot['services'] if s['enabled'] and not s['ready'])
            message=f'正在等待：{waiting or "服务健康检查"}'
            if message!=last:self.note(message,'starting');last=message
            time.sleep(1.5)
        raise RuntimeError('启动等待已超时，服务仍由系统托管。请查看日志，或点击停止后重试。')
    def stop(self):
        self.note('正在停止视频取流、Agent 与本地模型…','stopping')
        r=run(['systemctl','--user','stop',UNIT],35)
        if r.returncode and systemd_state().get('LoadState')!='not-found':raise RuntimeError('托管服务停止失败，请查看日志。')
        # Legacy launches are recognized by exact project paths and process identities.
        r=run(['/bin/bash',str(ROOT/'stop.sh')],25)
        if r.returncode:raise RuntimeError('原有进程清理失败，请检查日志。')
        if project_processes():raise RuntimeError('仍有本项目进程未退出，请查看运行状态。')
        self.cache_at=0

MANAGER=Manager()

def logs():
    parts=[]
    try:
        r=run(['journalctl','--user','-u',UNIT,'-n','100','--no-pager','-o','cat'],4)
        if r.stdout.strip() and '-- No entries --' not in r.stdout:parts.append('【系统托管日志】\n'+r.stdout[-24000:])
    except (OSError,subprocess.TimeoutExpired):pass
    for name in ['agent-launcher.log','llm.log','vision.log']:
        path=ROOT/'data'/name
        try:
            with path.open('rb') as file:file.seek(max(0,path.stat().st_size-6000));tail=file.read().decode(errors='replace')
            parts.append(f'【{name} · 文件最后更新 {time.strftime("%H:%M:%S",time.localtime(path.stat().st_mtime))}】\n'+tail[-6000:])
        except OSError:pass
    return redact('\n\n'.join(parts)) or '暂无运行日志。启动系统后在这里查看。'

class Handler(BaseHTTPRequestHandler):
    server_version='VisionLauncher'
    def log_message(self,*args):pass
    def allowed_host(self):return self.headers.get('Host') in (f'127.0.0.1:{PANEL_PORT}',f'localhost:{PANEL_PORT}')
    def send(self,status,body,content_type='application/json; charset=utf-8'):
        if not isinstance(body,bytes):body=json.dumps(body,ensure_ascii=False).encode()
        self.send_response(status);self.send_header('Content-Type',content_type);self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer');self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'");self.end_headers();self.wfile.write(body)
    def do_GET(self):
        if not self.allowed_host():return self.send(403,{'error':'仅允许本机入口'})
        path=self.path.split('?',1)[0]
        if path=='/api/ping':return self.send(200,{'app':'vision-monitor-launcher','root':str(ROOT),'version':1})
        if path=='/api/status':return self.send(200,MANAGER.public())
        if path=='/api/logs':return self.send(200,{'logs':logs()})
        allowed={'/':('index.html','text/html; charset=utf-8'),'/style.css':('style.css','text/css; charset=utf-8'),'/app.js':('app.js','text/javascript; charset=utf-8'),'/mark.svg':('../mark.svg','image/svg+xml')}
        if path not in allowed:return self.send(404,{'error':'未找到资源'})
        name,mime=allowed[path];data=(WEB/name).read_bytes()
        if path=='/':data=data.replace(b'__CONTROL_TOKEN__',TOKEN.encode())
        self.send(200,data,mime)
    def do_POST(self):
        origins=(PANEL_URL,f'http://localhost:{PANEL_PORT}')
        if not self.allowed_host() or self.headers.get('Origin') not in origins or not hmac.compare_digest(self.headers.get('X-Control-Token',''),TOKEN):return self.send(403,{'error':'请从启动中心执行操作'})
        if self.path!='/api/action':return self.send(404,{'error':'未找到操作'})
        try:
            length=int(self.headers.get('Content-Length','0'))
            if length<1 or length>1024:raise ValueError('请求格式无效')
            action=json.loads(self.rfile.read(length)).get('action')
            accepted=MANAGER.submit(action)
            self.send(202 if accepted else 409,{'accepted':accepted,'message':'操作已开始' if accepted else '已有操作正在执行，请等待完成'})
        except (ValueError,TypeError):self.send(400,{'error':'请求格式或操作无效'})

# Installation does not enable login startup or restart an existing monitor.
def install():
    units=Path.home()/'.config/systemd/user';units.mkdir(parents=True,exist_ok=True)
    def quoted(path):return '"'+str(path).replace('\\','\\\\').replace('"','\\"').replace('%','%%')+'"'
    service=f'''[Unit]
Description=Vision Monitor - Camera, Agent and Local Models
StartLimitIntervalSec=180
StartLimitBurst=3

[Service]
Type=simple
WorkingDirectory={str(ROOT).replace(chr(37), chr(37)*2)}
ExecStart=/bin/bash {quoted(ROOT/'run.sh')}
Environment=PYTHONUNBUFFERED=1
Environment=PYTHONDONTWRITEBYTECODE=1
Restart=always
RestartSec=5
SuccessExitStatus=130 143
KillMode=control-group
TimeoutStopSec=25
UMask=0077

[Install]
WantedBy=default.target
'''
    panel=f'''[Unit]
Description=Vision Monitor Launch Console

[Service]
Type=simple
WorkingDirectory={str(ROOT).replace(chr(37), chr(37)*2)}
ExecStart=/usr/bin/python3 {quoted(ROOT/'launcher/control.py')} serve
Restart=on-failure
RestartSec=2
UMask=0077

[Install]
WantedBy=default.target
'''
    (units/UNIT).write_text(service);(units/PANEL_UNIT).write_text(panel)
    desktop=f'''[Desktop Entry]
Version=1.0
Type=Application
Name=智域启动中心
GenericName=智能视觉平台启动与运维
Comment=一键启停、环境检查、服务状态与运行日志
Exec={quoted(ROOT/'monitorctl')} panel
Path={ROOT}
Icon={ROOT/'launcher/mark.svg'}
Terminal=false
StartupNotify=false
Categories=System;Monitor;
Keywords=智域;安防;Agent;监控;启动;
'''
    apps=Path.home()/'.local/share/applications';apps.mkdir(parents=True,exist_ok=True)
    (apps/'vision-monitor.desktop').write_text(desktop)
    target=run(['xdg-user-dir','DESKTOP'],3).stdout.strip() if shutil.which('xdg-user-dir') else str(Path.home()/'Desktop')
    if target and Path(target).is_dir() and Path(target).resolve()!=Path.home():
        shortcut=Path(target)/'智域启动中心.desktop';shortcut.write_text(desktop);shortcut.chmod(0o755)
        if shutil.which('gio'):run(['gio','set',str(shortcut),'metadata::trusted','true'],3)
    r=run(['systemctl','--user','daemon-reload'],10)
    if r.returncode:raise RuntimeError('无法加载用户级系统服务。')
    if shutil.which('update-desktop-database'):run(['update-desktop-database',str(apps)],5)
    print('已安装「智域启动中心」桌面与应用菜单入口；未启用登录自启。')

def open_panel():
    ping=fetch_json(PANEL_URL+'/api/ping',.5)
    if ping and (ping.get('app')!='vision-monitor-launcher' or ping.get('root')!=str(ROOT)):raise RuntimeError('启动中心端口被其他项目使用。')
    if not ping:
        if systemd_state(PANEL_UNIT).get('LoadState')=='not-found':install()
        r=run(['systemctl','--user','start',PANEL_UNIT],8)
        if r.returncode:raise RuntimeError('启动中心启动失败，请查看 systemctl --user status '+PANEL_UNIT)
        for _ in range(30):
            ping=fetch_json(PANEL_URL+'/api/ping',.3)
            if ping and ping.get('root')==str(ROOT):break
            time.sleep(.15)
        else:raise RuntimeError('启动中心尚未就绪，请稍后重试。')
    subprocess.Popen(['xdg-open',PANEL_URL],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)

def main():
    parser=argparse.ArgumentParser(description='智域启动中心：桌面入口与服务管理')
    parser.add_argument('command',nargs='?',default='panel',choices=['panel','serve','install','start','stop','restart','status','doctor','logs','open'])
    command=parser.parse_args().command
    if command=='serve':
        server=ThreadingHTTPServer(('127.0.0.1',PANEL_PORT),Handler);server.daemon_threads=True;server.serve_forever()
    elif command=='install':install()
    elif command=='panel':open_panel()
    elif command=='status':print(json.dumps(MANAGER.public(),ensure_ascii=False,indent=2))
    elif command=='logs':print(logs())
    elif command=='doctor':
        ok=MANAGER.doctor()
        for c in MANAGER.checks:print(('✓' if c['ok'] else '!' if not c['required'] else '✗')+' '+c['name']+'：'+c['detail'])
        return 0 if ok else 1
    elif command=='open':
        state=MANAGER.status()
        if not state['services'] or not state['services'][0]['ready']:raise RuntimeError('监控服务未就绪，请先启动。')
        subprocess.Popen(['xdg-open',state['url']],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
    else:
        # CLI and desktop share one control server so operations cannot race.
        if not fetch_json(PANEL_URL+'/api/ping',.5):
            if systemd_state(PANEL_UNIT).get('LoadState')=='not-found':install()
            r=run(['systemctl','--user','start',PANEL_UNIT],8)
            if r.returncode:raise RuntimeError('启动中心服务不可用')
        ping=fetch_json(PANEL_URL+'/api/ping',2)
        if not ping or ping.get('app')!='vision-monitor-launcher' or ping.get('root')!=str(ROOT):raise RuntimeError('启动中心端口被其他项目占用。')
        with OPENER.open(PANEL_URL,timeout=5) as r:html=r.read().decode()
        token=re.search(r'name="control-token" content="([^"]+)"',html).group(1)
        req=urllib.request.Request(PANEL_URL+'/api/action',json.dumps({'action':command}).encode(),headers={'Origin':PANEL_URL,'X-Control-Token':token,'Content-Type':'application/json'})
        with OPENER.open(req,timeout=5) as r:json.load(r)
        while True:
            result=fetch_json(PANEL_URL+'/api/status',4)
            if result and result['operation']['phase'] not in ('running','checking','starting','stopping'):
                print(result['operation']['message']);return 1 if result['operation']['error'] else 0
            time.sleep(1)
    return 0

if __name__=='__main__':
    try:raise SystemExit(main())
    except (RuntimeError,ValueError,OSError,subprocess.TimeoutExpired) as exc:print('启动中心：'+redact(str(exc)),file=sys.stderr);raise SystemExit(1)
