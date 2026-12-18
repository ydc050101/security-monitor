'use strict';
(() => {
  const byId=id=>document.getElementById(id), token=document.querySelector('meta[name="control-token"]').content;
  const icons={backend:'▦',mcp:'◇',a2a:'⌁',llm:'✧',vision:'◎'};
  let state=null,connected=false,pending=false,loading=false,activePanel='activity',logLoading=false;
  const busy=()=>pending||['running','checking','starting','stopping'].includes(state?.operation.phase);
  const node=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text!=null)n.textContent=text;return n;};
  function render() {
    if(!state)return;
    const up=state.state==='ready'||state.state==='degraded',services=state.services||[],enabled=services.filter(s=>s.enabled),ready=enabled.filter(s=>s.ready).length,isBusy=busy();
    const titles={ready:'系统已就绪',degraded:'核心服务已就绪',partial:'部分服务正在运行',stopped:'准备好，开始新的感知',error:'系统状态需要检查',conflict:'服务端口需要检查'};
    const labels={ready:'运行就绪',degraded:'降级运行',partial:'部分就绪',stopped:'系统已停止',error:'配置异常',conflict:'端口冲突'};
    byId('heroLabel').textContent=isBusy?'正在执行操作':labels[state.state]||'正在检查';
    byId('heroTitle').textContent=isBusy?{checking:'正在检查运行环境',starting:'正在唤醒视觉与协作服务',stopping:'正在安全停止系统',running:'正在处理你的请求'}[state.operation.phase]||'正在执行操作':titles[state.state]||'读取系统状态';
    byId('heroDescription').textContent=isBusy?state.operation.message:state.error|| (up?'视频监控与协作服务已可用，进入工作台查看现场。':state.state==='partial'?'查看下方服务状态，重启可重新编排整套服务。':'一键启动视频监控、Agent 协作与已配置的本地模型。');
    byId('heroDot').dataset.state=state.state;byId('orb').dataset.state=state.state;byId('orb').dataset.busy=String(isBusy);
    byId('serviceFraction').textContent=`${ready} / ${enabled.length}`;
    byId('startButton').disabled=!connected||isBusy||up;
    byId('startText').textContent=up?'系统已启动':isBusy?'正在执行…':'启动系统';
    byId('stopButton').disabled=!connected||(isBusy&&!['start','restart'].includes(state.operation.action))||(!isBusy&&state.state==='stopped');
    byId('stopButton').textContent=isBusy&&['start','restart'].includes(state.operation.action)?'□ 取消启动并停止':'□ 停止系统';
    byId('restartButton').disabled=!connected||isBusy;
    byId('doctorButton').disabled=!connected||isBusy;
    const open=byId('openButton'),canOpen=connected&&services.some(s=>s.id==='backend'&&s.ready)&&state.operation.phase!=='stopping';
    open.href=canOpen?state.url:'#';open.classList.toggle('disabled',!canOpen);open.setAttribute('aria-disabled',String(!canOpen));
    byId('ownership').textContent=state.external?'当前由原有启动方式运行 · 点击“重启系统”后切换为系统托管':state.managed?'系统服务托管 · 异常退出自动恢复 · 关闭页面与终端不影响运行':'按需启动 · 不自动登录自启 · 服务日志由系统统一收集';
    byId('operationState').textContent=state.operation.message;byId('operationState').dataset.error=String(state.operation.error);
    const container=byId('services'),key=JSON.stringify(services);
    if(container.dataset.key!==key){container.dataset.key=key;container.replaceChildren(...services.map(s=>{const card=node('article','service');card.dataset.ready=String(s.ready);card.dataset.enabled=String(s.enabled);const head=node('div','service-head');head.append(node('span','service-icon',icons[s.id]||'◇'),node('span','service-badge',!s.enabled?'未启用':s.ready?'已就绪':isBusy?'等待就绪':'未就绪'));card.append(head,node('h4','',s.title),node('p','',s.subtitle),node('span','service-port',`PORT ${s.port}`));return card;}));}
    const history=state.history||[];byId('activityEmpty').hidden=history.length>0;
    const hkey=JSON.stringify(history);if(byId('activityList').dataset.key!==hkey){byId('activityList').dataset.key=hkey;byId('activityList').replaceChildren(...history.slice().reverse().map(item=>{const li=node('li');li.dataset.error=String(item.error);li.append(node('time','',new Date(item.ts*1000).toLocaleTimeString('zh-CN',{hour12:false})),node('span','',item.message));return li;}));}
    const checks=state.checks||[];byId('checksEmpty').hidden=checks.length>0;const ckey=JSON.stringify(checks);if(byId('checks').dataset.key!==ckey){byId('checks').dataset.key=ckey;byId('checks').replaceChildren(...checks.map(c=>{const row=node('div','check');row.dataset.ok=String(c.ok);const copy=node('div');copy.append(node('strong','',c.name),node('p','',c.detail));row.append(node('span','check-icon',c.ok?'✓':c.required?'✕':'!'),copy);return row;}));}
    const issues=checks.filter(c=>!c.ok).length;byId('checksBadge').hidden=!issues;byId('checksBadge').textContent=issues;
    byId('lastUpdated').textContent=`同步于 ${new Date().toLocaleTimeString('zh-CN',{hour12:false})}`;
  }
  async function refresh(){if(loading||document.hidden)return;loading=true;try{const r=await fetch('/api/status',{cache:'no-store',signal:AbortSignal.timeout(7000)});if(!r.ok)throw Error();state=await r.json();connected=true;byId('connectionError').hidden=true;render();}catch(_){connected=false;byId('connectionError').hidden=false;for(const id of ['startButton','stopButton','restartButton','doctorButton'])byId(id).disabled=true;byId('openButton').classList.add('disabled');byId('openButton').setAttribute('aria-disabled','true');}finally{loading=false;}}
  async function action(name){if(!connected||pending)return;pending=true;render();try{const r=await fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json','X-Control-Token':token},body:JSON.stringify({action:name}),signal:AbortSignal.timeout(7000)});const result=await r.json();if(!r.ok)byId('operationState').textContent=result.message||result.error||'操作失败';if(name==='doctor')selectPanel('checks');else selectPanel('activity');}catch(_){byId('operationState').textContent='操作请求未完成，请等待状态同步后重试。';}finally{pending=false;await refresh();}}
  async function refreshLogs(){if(logLoading||document.hidden)return;logLoading=true;try{const r=await fetch('/api/logs',{cache:'no-store',signal:AbortSignal.timeout(7000)});if(!r.ok)throw Error();const data=await r.json();byId('logs').textContent=data.logs;}catch(_){byId('logs').textContent='日志暂不可用，请稍后刷新。';}finally{logLoading=false;}}
  function selectPanel(name,focus=false){activePanel=name;for(const tab of document.querySelectorAll('[data-panel]')){const active=tab.dataset.panel===name;tab.setAttribute('aria-selected',String(active));tab.tabIndex=active?0:-1;byId(`${tab.dataset.panel}Panel`).hidden=!active;if(active&&focus)tab.focus();}if(name==='logs')refreshLogs();}
  const tabs=[...document.querySelectorAll('[data-panel]')];tabs.forEach((tab,i)=>{tab.addEventListener('click',()=>selectPanel(tab.dataset.panel));tab.addEventListener('keydown',e=>{let n;if(e.key==='ArrowRight')n=(i+1)%tabs.length;if(e.key==='ArrowLeft')n=(i+tabs.length-1)%tabs.length;if(e.key==='Home')n=0;if(e.key==='End')n=tabs.length-1;if(n!==undefined){e.preventDefault();selectPanel(tabs[n].dataset.panel,true);}});});
  byId('startButton').addEventListener('click',()=>action('start'));byId('stopButton').addEventListener('click',()=>action('stop'));byId('restartButton').addEventListener('click',()=>action('restart'));byId('doctorButton').addEventListener('click',()=>action('doctor'));byId('refreshLogs').addEventListener('click',refreshLogs);
  byId('openButton').addEventListener('click',e=>{if(e.currentTarget.getAttribute('aria-disabled')==='true')e.preventDefault();});
  document.addEventListener('visibilitychange',()=>{if(!document.hidden){refresh();if(activePanel==='logs')refreshLogs();}});
  setInterval(refresh,2000);setInterval(()=>{if(activePanel==='logs')refreshLogs();},5000);setInterval(()=>byId('clock').textContent=new Date().toLocaleTimeString('zh-CN',{hour12:false}),1000);refresh();
})();
