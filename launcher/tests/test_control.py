import importlib.util
import json
from pathlib import Path
import socket
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

spec=importlib.util.spec_from_file_location('launch_control',Path(__file__).resolve().parents[1]/'control.py')
c=importlib.util.module_from_spec(spec);spec.loader.exec_module(c)
CONFIG={'HOST':'127.0.0.1','PORT':18010,'AGENT_MCP_PORT':18011,'AGENT_A2A_PORT':18012,'MONITOR_AGENT_ENABLED':'1','MONITOR_LOCAL_LLM':'1','MONITOR_LOCAL_VISION':'1'}
class Result:
 returncode=0;stdout='';stderr=''
class LifecycleTests(unittest.TestCase):
 def test_unmanaged_ready_is_idempotent(self):
  m=c.Manager()
  with patch.object(m,'status',return_value={'state':'ready','external':True}),patch.object(c,'run') as execute:
   m.start();execute.assert_not_called()
  self.assertEqual(m.operation['phase'],'done')
 def test_partial_legacy_requires_explicit_restart(self):
  m=c.Manager()
  with patch.object(m,'status',return_value={'state':'partial','external':True}),patch.object(c,'run') as execute:
   with self.assertRaisesRegex(RuntimeError,'原有方式'):m.start()
   execute.assert_not_called()
 def test_port_conflict_never_starts_or_kills(self):
  with socket.socket() as listener:
   listener.bind(('127.0.0.1',0));cfg={**CONFIG,'PORT':listener.getsockname()[1]}
   m=c.Manager()
   with patch.object(m,'status',return_value={'state':'stopped','external':False}),patch.object(m,'doctor',return_value=True),patch.object(c,'settings',return_value=cfg),patch.object(c,'run') as execute:
    with self.assertRaisesRegex(RuntimeError,'端口'):m.start()
    execute.assert_not_called()
 def test_single_flight_and_cancel(self):
  m=c.Manager()
  with patch.object(c.threading,'Thread') as thread:
   self.assertTrue(m.submit('start'));self.assertFalse(m.submit('restart'));self.assertTrue(m.submit('stop'));self.assertTrue(m.cancel.is_set());self.assertEqual(thread.call_count,1)
  with patch.object(m,'stop') as stop:m.perform('start');stop.assert_called_once()
  self.assertEqual(m.operation['phase'],'done');self.assertFalse(m.operation['error'])
 def test_stop_targets_only_unit_and_project_script(self):
  m=c.Manager()
  with patch.object(c,'run',return_value=Result()) as execute,patch.object(c,'project_processes',return_value=[]):m.stop()
  self.assertEqual(execute.call_args_list[0].args[0],['systemctl','--user','stop',c.UNIT])
  self.assertEqual(execute.call_args_list[1].args[0],['/bin/bash',str(c.ROOT/'stop.sh')])
 def test_start_waits_for_readiness(self):
  m=c.Manager();ready={'state':'ready','services':[],'external':False}
  with patch.object(m,'status',side_effect=[{'state':'stopped','external':False},ready]),patch.object(m,'doctor',return_value=True),patch.object(c,'settings',return_value={**CONFIG,'PORT':0,'AGENT_MCP_PORT':0,'AGENT_A2A_PORT':0}),patch.object(c,'systemd_state',return_value={'ActiveState':'inactive'}),patch.object(c,'run',return_value=Result()) as execute:
   m.start()
  self.assertEqual(execute.call_args.args[0],['systemctl','--user','start','--no-block',c.UNIT]);self.assertEqual(m.operation['phase'],'done')
  self.assertEqual(execute.call_count,1)
 def test_failed_start_clears_limit_before_starting(self):
  m=c.Manager();ready={'state':'ready','services':[],'external':False}
  with patch.object(m,'status',side_effect=[{'state':'stopped','external':False},ready]),patch.object(m,'doctor',return_value=True),patch.object(c,'settings',return_value={**CONFIG,'PORT':0,'AGENT_MCP_PORT':0,'AGENT_A2A_PORT':0}),patch.object(c,'systemd_state',return_value={'ActiveState':'failed'}),patch.object(c,'run',return_value=Result()) as execute:
   m.start()
  self.assertEqual([call.args[0] for call in execute.call_args_list],[['systemctl','--user','reset-failed',c.UNIT],['systemctl','--user','start','--no-block',c.UNIT]])
 def test_reset_failure_does_not_issue_start(self):
  m=c.Manager();failure=Result();failure.returncode=1
  with patch.object(m,'status',return_value={'state':'stopped','external':False}),patch.object(m,'doctor',return_value=True),patch.object(c,'settings',return_value={**CONFIG,'PORT':0,'AGENT_MCP_PORT':0,'AGENT_A2A_PORT':0}),patch.object(c,'systemd_state',return_value={'ActiveState':'failed'}),patch.object(c,'run',return_value=failure) as execute:
   with self.assertRaisesRegex(RuntimeError,'无法重置'):m.start()
  self.assertEqual(execute.call_count,1)
 def test_models_can_degrade_without_faking_full_readiness(self):
  m=c.Manager()
  with patch.object(c,'settings',return_value=CONFIG),patch.object(c,'fetch_json',side_effect=[{'cameras':[]},{'worker':'running'},{'skills':[{}]},None,None]),patch.object(c,'project_processes',return_value=[123]),patch.object(c,'systemd_state',return_value={'ActiveState':'active'}):
   state=m.status()
  self.assertEqual(state['state'],'degraded');self.assertFalse(state['services'][-1]['ready'])
 def test_foreign_listener_not_adopted(self):
  m=c.Manager()
  with patch.object(c,'settings',return_value=CONFIG),patch.object(c,'fetch_json',return_value={'cameras':[],'worker':'running','skills':[{}],'status':'ok'}),patch.object(c,'project_processes',return_value=[]),patch.object(c,'systemd_state',return_value={'ActiveState':'inactive'}):
   state=m.status()
  self.assertEqual(state['state'],'conflict');self.assertFalse(state['external'])
 def test_logs_redact_secrets(self):
  text=c.redact('rtsp://fixture_placeholder:pass@10.0.0.5/live?token=hello MONITOR_REVIEW_TOKEN=secret Bearer sk-test api_key=private')
  for secret in ['fixture_placeholder:pass','hello','secret','sk-test','private']:self.assertNotIn(secret,text)
  self.assertIn('rtsp://***@10.0.0.5/live',text)

class FakeManager:
 def public(self):return {'state':'stopped'}
 def submit(self,action):
  if action not in ('start','stop','restart','doctor'):raise ValueError()
  return True
class HTTPTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.server=ThreadingHTTPServer(('127.0.0.1',0),c.Handler);cls.port=cls.server.server_port
  cls.port_patch=patch.object(c,'PANEL_PORT',cls.port);cls.port_patch.start();cls.url_patch=patch.object(c,'PANEL_URL',f'http://127.0.0.1:{cls.port}');cls.url_patch.start();cls.manager_patch=patch.object(c,'MANAGER',FakeManager());cls.manager_patch.start()
  cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True);cls.thread.start()
 @classmethod
 def tearDownClass(cls):
  cls.server.shutdown();cls.server.server_close();cls.thread.join();cls.manager_patch.stop();cls.url_patch.stop();cls.port_patch.stop()
 def request(self,path,headers=None,data=None):
  req=urllib.request.Request(f'http://127.0.0.1:{self.port}'+path,data=data,headers=headers or {})
  return urllib.request.urlopen(req,timeout=3)
 def test_local_status_and_page(self):
  with self.request('/api/status') as r:self.assertEqual(json.load(r)['state'],'stopped')
  with self.request('/') as r:
   self.assertIn(c.TOKEN,r.read().decode());self.assertIn("frame-ancestors 'none'",r.headers['Content-Security-Policy'])
 def test_cross_origin_and_missing_token_rejected(self):
  for headers in [{},{'Origin':'https://example.com','X-Control-Token':c.TOKEN}]:
   with self.assertRaises(urllib.error.HTTPError) as error:self.request('/api/action',headers,json.dumps({'action':'start'}).encode())
   self.assertEqual(error.exception.code,403)
 def test_rebinding_host_rejected(self):
  with self.assertRaises(urllib.error.HTTPError) as error:self.request('/api/status',{'Host':'evil.example'})
  self.assertEqual(error.exception.code,403)
 def test_local_authorized_action(self):
  with self.request('/api/action',{'Origin':f'http://127.0.0.1:{self.port}','X-Control-Token':c.TOKEN},b'{"action":"start"}') as r:self.assertEqual(r.status,202)
 def test_unknown_action_rejected(self):
  with self.assertRaises(urllib.error.HTTPError) as error:self.request('/api/action',{'Origin':f'http://127.0.0.1:{self.port}','X-Control-Token':c.TOKEN},b'{"action":"shell"}')
  self.assertEqual(error.exception.code,400)

if __name__=='__main__':unittest.main()
