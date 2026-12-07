import importlib.util,sys,tempfile,json,types,unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).parent
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))

class GuardTest(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  path=ROOT.parent/'scripts/recorder_storage.py'
  spec=importlib.util.spec_from_file_location('guard_test',path);self.m=importlib.util.module_from_spec(spec);sys.modules[spec.name]=self.m;spec.loader.exec_module(self.m)
  self.guard=self.m.StorageGuard(Path(self.tmp.name),'381');self.free=300*self.m.GB
  self.rows=[{'run_id':'held','raw_bytes':80*self.m.GB,'cleaned':False,'return_status':{'state':'local_only','automatic_return':False,'local_retention':True}},
             {'run_id':'nav','raw_bytes':10*self.m.GB,'cleaned':False,'return_status':{'state':'awaiting_cpfs'}}]
  self.guard.history=lambda force=False:self.rows
  self.mount=patch.object(self.m,'storage_mount_status',lambda p:{'ok':True});self.mount.start();self.addCleanup(self.mount.stop)
  self.disk=patch.object(self.m.shutil,'disk_usage',lambda p:types.SimpleNamespace(total=1000*self.m.GB,used=1000*self.m.GB-self.free,free=self.free));self.disk.start();self.addCleanup(self.disk.stop)
 def test_held_eighty_gb_does_not_block_ten_gb_navigation_backlog(self):
  r=self.guard.inspect();self.assertFalse(r['blocked']);self.assertEqual(r['backlog_bytes'],10*self.m.GB);self.assertEqual(r['local_retained_bytes'],80*self.m.GB)
 def test_actual_low_disk_still_blocks(self):
  self.free=24*self.m.GB;r=self.guard.inspect();self.assertTrue(r['blocked']);self.assertEqual(self.guard.latch['reason'],'disk_low_space')
 def test_actual_low_disk_still_stops_recording(self):
  self.free=21*self.m.GB;r=self.guard.inspect(recording=True,current_run_id='nav');self.assertEqual(r['auto_stop_reason'],'disk_low_space')
 def test_missing_mount_still_blocks(self):
  with patch.object(self.m,'storage_mount_status',lambda p:{'ok':False,'reason':'missing'}):self.assertTrue(self.guard.inspect()['blocked'])
 def test_automatic_navigation_backlog_still_blocks(self):
  self.rows[1]['raw_bytes']=60*self.m.GB;self.assertTrue(self.guard.inspect()['blocked'])
 def test_unverified_local_state_does_not_skip_backlog(self):
  self.rows[0]['return_status']={'state':'local_only'};self.assertTrue(self.guard.inspect()['blocked'])
 def test_previous_low_disk_latch_can_recover_without_uploading_held_data(self):
  self.rows[1]['cleaned']=True;self.guard.latch={'latched':True,'reason':'disk_low_space','pending_run_ids':['held','nav']};self.assertFalse(self.guard.inspect()['blocked'])

if __name__=='__main__':unittest.main(verbosity=2)
