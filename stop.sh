#!/usr/bin/env bash
# Stop only this project's monitoring stack, including detached launches.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python3 - "$ROOT" <<'PY'
import os
import signal
import sys
import time
from pathlib import Path

root=Path(sys.argv[1]).resolve()

def info(pid):
    try:
        proc=Path('/proc')/str(pid)
        stat=(proc/'stat').read_text().rsplit(')',1)[1].split()
        if stat[0]=='Z':return None
        return {'birth':stat[19], 'parent':int(stat[1]),
                'cwd':(proc/'cwd').resolve(),
                'args':[s.decode(errors='replace') for s in (proc/'cmdline').read_bytes().split(b'\0') if s],
                'exe':(proc/'exe').resolve()}
    except (OSError,ValueError):return None

def owned(record):
    if record['cwd'] not in (root,root/'backend'):return False
    args=record['args']
    if not args:return False
    launcher=(Path(args[0]).name in ('bash','sh') and len(args)>1 and Path(args[1]).name in ('run.sh','run-with-agent.sh'))
    monitor=('app.py' in args and Path(args[0]).name.startswith('python'))
    agent=any(a in ('agent.service:app','agent.device_service:app','app:app','backend.app:app') for a in args)
    model=record['exe']==root/'.local-llm/llama/llama-server'
    return launcher or monitor or agent or model

records={int(p.name):record for p in Path('/proc').iterdir() if p.name.isdigit() and (record:=info(int(p.name)))}
targets={pid:record for pid,record in records.items() if owned(record)}
if not targets:
    print('本项目监控、Agent 与本地 LLM 已经停止。')
    raise SystemExit(0)
# Capture descendant identities before their parent can exit; never match by port.
family=dict(targets)
while True:
    children={pid:record for pid,record in records.items() if record['parent'] in family and pid not in family}
    if not children:break
    family.update(children)

def send(pid, sig):
    current=info(pid)
    if current and current['birth']==family[pid]['birth']:
        try:os.kill(pid,sig)
        except ProcessLookupError:pass

heads=[pid for pid,record in targets.items() if record['parent'] not in family]
for pid in heads:send(pid,signal.SIGTERM)
deadline=time.monotonic()+15
while time.monotonic()<deadline:
    remaining=[pid for pid,record in family.items() if (current:=info(pid)) and current['birth']==record['birth']]
    if not remaining:break
    time.sleep(.1)
else:
    for pid in reversed(remaining):send(pid,signal.SIGKILL)
print('已停止本项目监控、MCP、A2A、本地 LLM 及取流子进程。')
PY
