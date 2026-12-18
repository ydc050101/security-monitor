import copy
from datetime import datetime
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from zoneinfo import ZoneInfo
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from duty import clean_schedule,normalize_posts,evaluate_duty,legacy_posts
from config import DetectionConfig,load_settings
from detector import CameraAI
from workstation_api import WorkstationRepository,RevisionConflict

def stamp(value):return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
def post(**kw):return {'id':1,'name':'岗位1','box':[.1,.1,.4,.8],'enabled':True,'paused_until':None,'schedule':{'enabled':True,'timezone':'Asia/Shanghai','shifts':[{'days':[0,1,2,3,4],'start':'08:00','end':'18:00','breaks':[{'start':'12:00','end':'13:00'}]}]},**kw}
def ai_for(rules):
 cfg=DetectionConfig(interval=.5,leave_seconds=1,absence_confirm_seconds=.5,workstations=[p['box'] for p in rules],workstation_rules=rules,workstations_configured=True)
 camera=type('Camera',(),{'id':'test','name':'test','broadcast_json':lambda self,payload:None})()
 detector=type('Detector',(),{'ready':True,'error':''})()
 return CameraAI(camera,cfg,detector,lambda *args:None)

class DutyTests(unittest.TestCase):
 def test_daily_boundaries_and_weekends(self):
  p=post()
  for text,reason in [('2026-12-07T07:59:59','off_duty'),('2026-12-07T08:00:00','active'),('2026-12-07T12:00:00','break'),('2026-12-07T13:00:00','active'),('2026-12-07T18:00:00','off_duty'),('2026-12-12T10:00:00','off_duty')]:
   self.assertEqual(evaluate_duty(p,stamp(text))['reason'],reason)
 def test_overnight_is_owned_by_shift_start_day(self):
  p=post(schedule=clean_schedule({'enabled':True,'shifts':[{'days':[0,4],'start':'22:00','end':'06:00','breaks':[{'start':'23:30','end':'00:15'}]}]}))
  for value,reason in [('2026-12-07T22:00','active'),('2026-12-08T00:00','break'),('2026-12-08T00:15','active'),('2026-12-08T06:00','off_duty'),('2026-12-12T01:00','active'),('2026-12-12T22:00','off_duty')]:self.assertEqual(evaluate_duty(p,stamp(value))['reason'],reason)
 def test_disabled_pause_and_always_on(self):
  self.assertEqual(evaluate_duty(post(enabled=False),0)['reason'],'disabled')
  self.assertEqual(evaluate_duty(post(paused_until=100),99)['reason'],'paused')
  self.assertTrue(evaluate_duty(post(schedule={'enabled':False}),100)['allowed'])
  p=normalize_posts([post(pause_minutes=30)],now=100)[0]
  self.assertEqual(p['paused_until'],1900)
  self.assertIsNone(normalize_posts([{**p,'pause_minutes':0}],now=101)[0]['paused_until'])
 def test_invalid_regions_ids_and_schedules(self):
  for value in [[post(),post()], [post(box=[0,0,float('nan'),1])],[post(id=True)],[post(name='')],[post(box=[.2,.2,.201,.4])]]:
   with self.assertRaises(ValueError):normalize_posts(value,100)
  for schedule in [{'enabled':True,'shifts':[]},{'enabled':True,'shifts':[{'days':[0],'start':'08:00','end':'08:00'}]},{'enabled':True,'shifts':[{'days':[0],'start':'08:00','end':'18:00','breaks':[{'start':'19:00','end':'20:00'}]}]}]:
   with self.assertRaises(ValueError):clean_schedule(schedule)
 def test_minimum_box_size_tolerates_float_roundoff(self):
  self.assertEqual(len(normalize_posts([post(box=[.1,.1,.11,.11])])),1)
 def test_week_wrap_overlap_rejected(self):
  with self.assertRaisesRegex(ValueError,'重叠'):clean_schedule({'enabled':True,'shifts':[{'days':[6],'start':'22:00','end':'03:00'},{'days':[0],'start':'02:00','end':'04:00'}]})
 def test_adjacent_shifts_do_not_overlap(self):
  self.assertEqual(len(clean_schedule({'enabled':True,'shifts':[{'days':[0],'start':'08:00','end':'12:00'},{'days':[0],'start':'12:00','end':'18:00'}]})['shifts']),2)

class ScheduledDetectionTests(unittest.TestCase):
 def test_no_alarms_during_break_and_fresh_timer_after_resume(self):
  ai=ai_for([post()]);start=stamp('2026-12-07T11:59:55')
  for i in range(6):out=ai._apply_seats(start+i*.5,.5,{},[],100,100)
  self.assertEqual(out['state'],'absent')
  out=ai._apply_seats(stamp('2026-12-07T12:30'),.5,{},[],100,100)
  self.assertFalse(out['alert']);self.assertEqual(out['seats'][0]['state'],'break');self.assertEqual(out['seats'][0]['absent_seconds'],0)
  out=ai._apply_seats(stamp('2026-12-07T13:00'),.5,{},[],100,100)
  self.assertFalse(out['alert']);self.assertEqual(out['seats'][0]['absent_seconds'],0)
 def test_skipping_entire_break_still_resets_timer(self):
  ai=ai_for([post()]);before=stamp('2026-12-07T11:59:55')
  for i in range(6):ai._apply_seats(before+i*.5,.5,{},[],100,100)
  out=ai._apply_seats(stamp('2026-12-07T13:00'),.5,{},[],100,100)
  self.assertFalse(out['alert']);self.assertEqual(out['seats'][0]['absent_seconds'],0)
 def test_disabled_post_does_not_steal_person_match(self):
  rules=legacy_posts([[0,0,.6,1],[.1,0,.7,1]]);rules[0]['enabled']=False;ai=ai_for(rules)
  person={'box':[10,10,50,90],'kp':[]}
  for i in range(6):out=ai._apply_seats(i*.5,.5,{},[person],100,100)
  self.assertEqual(out['seats'][0]['state'],'disabled');self.assertEqual(out['seats'][1]['state'],'present')
 def test_hot_save_preserves_unchanged_post_timer(self):
  rules=legacy_posts([[0,0,.4,1],[.6123456789,0,1,1]]);ai=ai_for(rules)
  for i in range(5):ai._apply_seats(i*.5,.5,{},[],100,100)
  state=ai._seat_states[2];seconds=state.absent_s
  updated=copy.deepcopy(rules);updated[0]['name']='新岗位'
  ai.apply_workstation_config(normalize_posts(updated))
  self.assertIs(ai._seat_states[2],state);self.assertEqual(state.absent_s,seconds);self.assertEqual(ai._seat_states[1].absent_s,0)
 def test_explicit_empty_does_not_fall_back_to_whole_camera_alarm(self):
  ai=ai_for([]);outputs=[];ai.camera.broadcast_json=outputs.append
  ai._apply(b'',{'persons':[],'people':0,'width':100,'height':100},time.time())
  self.assertEqual(outputs[-1]['seats'],[]);self.assertFalse(outputs[-1]['alert']);self.assertEqual(outputs[-1]['state'],'off_duty');self.assertTrue(outputs[-1]['workstations_configured'])

class RepositoryTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.path=Path(self.temp.name)/'cameras.json'
  self.path.write_text(json.dumps({'notify':{'password':'secret'},'cameras':[{'id':'test','name':'camera','url':'rtsp://secret','detection':{'workstations':[[.1,.1,.4,.8]]}}]}));self.repo=WorkstationRepository(self.path)
 def test_round_trip_backup_private_and_version_conflict(self):
  before=self.repo.get('test');self.assertNotIn('secret',json.dumps(before));self.assertFalse(before['workstations'][0]['schedule']['enabled'])
  result=self.repo.save('test',before['revision'],[post()]);self.assertNotEqual(before['revision'],result['revision'])
  camera,_=load_settings(self.path);self.assertEqual(camera[0].detection.workstation_rules[0]['schedule'],post()['schedule'])
  backups=list((self.path.parent/'.workstation-history').glob('*.json'));self.assertEqual(len(backups),1);self.assertEqual(backups[0].stat().st_mode&0o777,0o600)
  with self.assertRaises(RevisionConflict):self.repo.save('test',before['revision'],[])
  self.assertEqual(len(self.repo.get('test')['workstations']),1)
 def test_empty_save_persists_explicit_manual_mode(self):
  data=self.repo.get('test');self.repo.save('test',data['revision'],[])
  cams,_=load_settings(self.path);self.assertTrue(cams[0].detection.workstations_configured);self.assertEqual(cams[0].detection.workstations,[])

if __name__=='__main__':unittest.main()
