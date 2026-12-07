"""Only local fixtures: selected-done third session and exact exited pidfd guard."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('third_reclaim', Path(__file__).with_name('reclaim_verified_source.py'))
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)


class Guards(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='third-reclaim-guard-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(M, 'SOURCE', self.source))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.selected = dict(run_id=M.THIRD_RUN, session_dir=str(self.source/M.THIRD_RUN),
                             phase='done', error='')

    def test_exact_completed_selection_allowed(self):
        self.assertEqual(M.validate_recorder_state(self.selected, M.THIRD_RUN)['phase'], 'done')

    def test_active_uncertain_phases_all_refused(self):
        for phase in ('recording','starting','stopping','packing','finalizing','error','aborted','idle',None):
            with self.subTest(phase=phase), self.assertRaises(M.ReclaimError):
                M.validate_recorder_state(dict(self.selected, phase=phase), M.THIRD_RUN)

    def test_identity_conflicts_and_error_refused(self):
        for changes in ({'run_id':None}, {'run_id':'other'}, {'session_dir':self.selected['session_dir']+'/raw'},
                        {'session_dir':str(self.source/'other')}, {'session_dir':''},
                        {'session_dir':'relative'}, {'error':'failure'}, {'recording':True}):
            with self.subTest(changes=changes), self.assertRaises(M.ReclaimError):
                M.validate_recorder_state(dict(self.selected, **changes), M.THIRD_RUN)

    def test_other_active_recording_not_modified(self):
        row=dict(run_id='new_run', session_dir=str(self.source/'new_run'), phase='recording')
        self.assertEqual(M.validate_recorder_state(row, M.THIRD_RUN), row)

    def test_original_old_selected_rule_unchanged(self):
        for run in M.OLD_RUNS:
            with self.assertRaises(M.ReclaimError):
                M.validate_recorder_state(dict(self.selected, run_id=run, session_dir=str(self.source/run)), run)

    def zombie(self, state='Z', ppid=70374, ticks=376485, vsize=0, rss=0):
        process=self.root/'186276'
        (process/'fd').mkdir(parents=True,exist_ok=True)
        fields=[state,str(ppid)]+['0']*17+[str(ticks),str(vsize),str(rss)]
        (process/'stat').write_text('186276 (python3) '+' '.join(fields))
        (process/'cmdline').write_bytes(b'')
        (process/'maps').write_bytes(b'')
        self.stack.enter_context(mock.patch.object(M.os,'pidfd_open',return_value=998877,create=True))
        self.close=self.stack.enter_context(mock.patch.object(M.os,'close'))
        self.poll=self.stack.enter_context(mock.patch.object(M.select,'select',return_value=([998877],[],[])))
        return process

    def test_exited_empty_zombie_allowed_and_pidfd_closed(self):
        self.assertTrue(M.verified_exited_old_deriver(self.zombie()))
        M.os.pidfd_open.assert_called_once_with(186276,0)
        self.close.assert_called_once_with(998877)

    def test_precise_fd_eacces_allowed_only_after_exited_proof(self):
        process=self.zombie(); original=Path.iterdir
        def listing(p):
            if p==process/'fd':raise PermissionError('fixture denied')
            return original(p)
        with mock.patch.object(Path,'iterdir',listing):
            self.assertTrue(M.verified_exited_old_deriver(process))
            self.poll.return_value=([],[],[])
            with self.assertRaises(M.ReclaimError): M.verified_exited_old_deriver(process)

    def test_identity_reuse_nonzero_memory_and_nonzero_fds_rejected(self):
        for changes in ({'ppid':123},{'ticks':376486},{'vsize':1},{'rss':1}):
            with self.subTest(changes=changes),self.assertRaises(M.ReclaimError):
                M.verified_exited_old_deriver(self.zombie(**changes))
        process=self.zombie();(process/'fd'/'9').write_bytes(b'x')
        with self.assertRaises(M.ReclaimError):M.verified_exited_old_deriver(process)

    def test_live_exporter_never_bypassed(self):
        self.assertFalse(M.verified_exited_old_deriver(self.zombie(state='T')))

    def test_nonempty_maps_or_cmdline_refused(self):
        for name in ('maps','cmdline'):
            process=self.zombie();(process/name).write_bytes(b'not empty')
            with self.subTest(name=name), self.assertRaises(M.ReclaimError):
                M.verified_exited_old_deriver(process)

    def test_identity_change_after_pinning_refused(self):
        process=self.zombie();original=Path.read_text;count=0
        def reading(p,*args,**kwargs):
            nonlocal count
            text=original(p,*args,**kwargs)
            if p==process/'stat':
                count+=1
                if count>=2:text=text.replace('376485','376486')
            return text
        with mock.patch.object(Path,'read_text',reading),self.assertRaises(M.ReclaimError):
            M.verified_exited_old_deriver(process)

    def test_other_pids_do_not_receive_exemption(self):
        self.assertFalse(M.verified_exited_old_deriver(self.root/'1234'))


if __name__=='__main__':unittest.main()
