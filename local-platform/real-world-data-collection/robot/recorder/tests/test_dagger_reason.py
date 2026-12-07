import json,sys,tempfile,threading,unittest,urllib.request,urllib.error
from pathlib import Path
from unittest.mock import patch,MagicMock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import web_recorder as web
from collection_tasks import canonical_plan,generate_plan,DAGGER_REASONS

class DaggerTests(unittest.TestCase):
 def test_http_rejects_missing_reason_before_start(self):
  app=MagicMock();app.start_record.return_value={'ok':True};app.snapshot.return_value={}
  with patch.object(web,'APP',app):
   server=web.ThreadingHTTPServer(('127.0.0.1',0),web.Handler)
   thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
   try:
    url=f'http://127.0.0.1:{server.server_port}/api/record/start'
    body={'operator_name':'test','collection_task':generate_plan('dagger')}
    req=urllib.request.Request(url,data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})
    with self.assertRaises(urllib.error.HTTPError) as caught:urllib.request.urlopen(req)
    self.assertEqual(caught.exception.code,400);app.start_record.assert_not_called()
    body['collection_task']['dagger_reason']='heading_deviation'
    req=urllib.request.Request(url,data=json.dumps(body).encode(),headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(req) as r:self.assertEqual(r.status,200)
    self.assertEqual(app.start_record.call_args.kwargs['collection_task']['dagger_reason'],'heading_deviation')
   finally:server.shutdown();server.server_close();thread.join()
 def test_all_four_reasons_canonicalize(self):
  for reason,label in DAGGER_REASONS.items():
   p=canonical_plan({**generate_plan('dagger'),'dagger_reason':reason,'dagger_reason_label':'forged'},require_dagger_reason=True)
   self.assertEqual(p['dagger_reason'],reason);self.assertEqual(p['dagger_reason_label'],label)
 def test_missing_unknown_and_nonstring_rejected(self):
  for reason in ('',None,[],{},True,'unknown','即将碰撞'):
   with self.subTest(reason=reason),self.assertRaises(RuntimeError):
    canonical_plan({**generate_plan('dagger'),'dagger_reason':reason},require_dagger_reason=True)
 def test_preview_allowed_without_reason_other_categories_unchanged(self):
  self.assertEqual(generate_plan('dagger')['dagger_reason'],'')
  for category,action in [('navigation',None),('manipulation','pick_trash'),('manipulation','take_snack')]:
   p=generate_plan(category,action);self.assertEqual(canonical_plan(p,require_dagger_reason=True),p)
 def test_direct_start_rejects_before_storage_or_recording(self):
  app=web.RecorderApp.__new__(web.RecorderApp)
  app.operation_lock=threading.RLock();app.lock=threading.RLock()
  app.closing=False;app.state={'phase':'verified'};app.record_proc=None
  app.storage_guard=MagicMock();app._set_task=MagicMock()
  with self.assertRaisesRegex(RuntimeError,'DAgger'):
   app.start_record(operator_name='test',collection_task=generate_plan('dagger'))
  app.storage_guard.inspect.assert_not_called();app._set_task.assert_not_called()
 def test_reason_persisted_in_episode_and_start_event(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp);config=root/'rec.conf';config.write_text('topics { /test: std_msgs/msg/String }')
   task=root/'task.json';task.write_text('{}')
   with patch.object(web,'load_ros_env',return_value={}):
    app=web.RecorderApp(config,root/'out',root,task,robot_id='test')
   app.state['phase']='verified'
   proc=MagicMock();proc.poll.return_value=None
   with patch.object(app.storage_guard,'inspect',return_value={'blocked':False,'probe_ok':True}),patch.object(web.subprocess,'Popen',return_value=proc),patch.object(web.time,'sleep'),patch.object(app,'_publish_task_marks'),patch.object(web.threading,'Thread'),patch.object(app,'snapshot',return_value={}):
    app.start_record(operator_name='test',collection_task={**generate_plan('dagger'),'dagger_reason':'collision_recovery'})
   try:
    self.assertEqual(app.state['phase'],'recording',app.state.get('error'))
    episode=json.loads((app.session/'episode.json').read_text(encoding='utf-8'))
    self.assertEqual(episode['dagger_reason'],'collision_recovery')
    self.assertEqual(episode['dagger_reason_label'],'脱困（已发生碰撞）')
    self.assertEqual(episode['collection_task']['dagger_reason'],'collision_recovery')
    events=[json.loads(x) for x in (app.session/'events.jsonl').read_text(encoding='utf-8').splitlines()]
    self.assertTrue(any(e.get('dagger_reason')=='collision_recovery' for e in events))
   finally:
    if app.session_lease:app.session_lease.release()

if __name__=='__main__':unittest.main()
