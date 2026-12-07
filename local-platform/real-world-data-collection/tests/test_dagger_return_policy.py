import ast,json,tempfile,time,unittest,types,sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'transfer'))
from robot_return_policy import hold_reason,hold_local_dagger

class Lease:
    active=0
    def __init__(self,session):pass
    def acquire(self):type(self).active+=1
    def release(self):type(self).active-=1

def read(p,default=None):return json.loads(p.read_text(encoding='utf8')) if p.exists() else default
def write(p,data):p.write_text(json.dumps(data),encoding='utf8')

class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name);self.out=self.base/'recordings';self.session=self.out/'431'/'2026-11-10'/'dagger_new'
        self.session.mkdir(parents=True)
        self.policy={'schema_version':'vln-return-policy-1','output_root':str(self.out),'dagger_mode':'local_only',
                     'effective_at':'2026-11-10T13:00:00+00:00','existing_dagger_sessions':['431/2026-11-10/dagger_old']}
        self.episode={'task_category':'dagger','started_at':'2026-11-10T13:01:00+00:00'}
        write(self.base/'return_policy.json',self.policy);write(self.session/'episode.json',self.episode)
    def reason(self,episode=None,previous=None):return hold_reason(self.session,self.out,self.base,episode or self.episode,previous or {})
    def hold(self):return hold_local_dagger(self.session,self.out,self.base,read_json=read,atomic_json=write,lease_factory=Lease)
    def test_new_dagger_retained_without_payload_change(self):
        before=(self.session/'episode.json').read_bytes();self.assertTrue(self.hold());self.assertEqual(read(self.session/'return_status.json')['state'],'local_only')
        self.assertEqual(before,(self.session/'episode.json').read_bytes());self.assertEqual(Lease.active,0)
    def test_existing_allowlisted_episode_keeps_returning(self):
        self.policy['existing_dagger_sessions'].append(self.session.relative_to(self.out).as_posix());write(self.base/'return_policy.json',self.policy)
        self.assertIsNone(self.reason())
    def test_pre_cutover_active_session_keeps_returning(self):self.assertIsNone(self.reason({'task_type':'DAgger','started_at':'2026-11-10T12:59:00+00:00'}))
    def test_navigation_is_unchanged(self):self.assertIsNone(self.reason({'task_category':'navigation','started_at':self.episode['started_at']}))
    def test_nested_dagger_and_untrusted_timestamp_held(self):self.assertTrue(self.reason({'collection_task':{'category':'dagger'},'started_at':'bad'}))
    def test_malformed_policy_fails_closed_for_dagger_only(self):
        (self.base/'return_policy.json').write_text('broken');self.assertTrue(self.reason());self.assertIsNone(self.reason({'task_type':'PointNav'}))
    def test_wrong_root_fails_closed(self):
        self.policy['output_root']='/another/root';write(self.base/'return_policy.json',self.policy);self.assertTrue(self.reason())
    def test_manual_release_is_explicit(self):
        self.policy['manual_release_sessions']=[self.session.relative_to(self.out).as_posix()];write(self.base/'return_policy.json',self.policy);self.assertIsNone(self.reason())
    def test_repeat_poll_does_not_rewrite_status(self):
        self.hold();before=(self.session/'return_status.json').read_bytes();self.hold();self.assertEqual(before,(self.session/'return_status.json').read_bytes())
    def test_lost_policy_does_not_release_existing_hold(self):
        self.hold();(self.base/'return_policy.json').unlink();self.assertTrue(self.hold())
    def test_recreated_policy_with_later_cutoff_keeps_existing_hold(self):
        self.hold();self.policy['effective_at']='2026-11-20T00:00:00+00:00'
        write(self.base/'return_policy.json',self.policy);self.assertTrue(self.hold())
    def test_malformed_allowlists_cannot_release_data(self):
        for key in ('existing_dagger_sessions','manual_release_sessions'):
            for value in (self.session.relative_to(self.out).as_posix(),[None],['../escape']):
                self.policy[key]=value;write(self.base/'return_policy.json',self.policy)
                self.assertTrue(self.hold())
            self.policy[key]=[]
    def test_explicit_release_overrides_previous_hold(self):
        self.hold();self.policy['manual_release_sessions']=[self.session.relative_to(self.out).as_posix()]
        write(self.base/'return_policy.json',self.policy);self.assertFalse(self.hold())
    def test_all_worker_variants_skip_upload_and_receipt_and_cleanup(self):
        from unittest.mock import patch
        mod=types.ModuleType('recorder_runtime');mod.SessionLease=Lease
        mock_modules=patch.dict(sys.modules, {'recorder_runtime':mod});mock_modules.start();self.addCleanup(mock_modules.stop)
        for file in [Path(__file__).resolve().parents[1]/'transfer/robot_return_worker.py']:
            tree=ast.parse(file.read_text(encoding='utf8'));node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='process')
            calls=[];env={'Path':Path,'__file__':str(self.base/'robot_return_worker.py'),'read_json':read,'atomic_json':write,
                         '_process_auto_return':lambda *a,**kw:calls.append(kw)}
            exec(compile(ast.Module(body=[node],type_ignores=[]),str(file),'exec'),env)
            args=types.SimpleNamespace(output=self.out)
            env['process'](self.session,args,object());env['process'](self.session,args,object(),receipt_only=True)
            self.assertEqual(calls,[],str(file))
            write(self.session/'episode.json',{'task_type':'PointNav'})
            env['process'](self.session,args,object());self.assertEqual(calls,[{}],str(file))
            write(self.session/'episode.json',self.episode)

if __name__=='__main__':unittest.main(verbosity=2)
