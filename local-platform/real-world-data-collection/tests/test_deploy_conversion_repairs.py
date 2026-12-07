import importlib.util
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location('deploy_conversion_repairs', Path(__file__).with_name('deploy_conversion_repairs.py'))
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class Workflow:
    def __init__(self, path):
        self.path = path

    def _connect(self):
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        return con


class ExactClaimTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workflow = Workflow(str(Path(self.temp.name) / 'workflow.sqlite3'))
        with closing(self.workflow._connect()) as con, con:
            con.executescript('''
                CREATE TABLE jobs(id TEXT PRIMARY KEY, session_id TEXT, payload_json TEXT, status TEXT,
                  attempts INTEGER, available_at REAL, owner TEXT, lease_until REAL, updated_at TEXT);
                CREATE TABLE current_jobs(session_id TEXT PRIMARY KEY, job_id TEXT, status TEXT, updated_at TEXT);
            ''')
            for sid, job, status, version in [('target', 'new-job', 'queued', 4), ('other', 'other-job', 'queued', 2),
                                               ('old-failure', 'old-job', 'failed', 1)]:
                con.execute('INSERT INTO jobs VALUES(?,?,?,?,0,0,NULL,NULL,NULL)',
                            (job, sid, json.dumps({'document': {'version': version}}), status))
                con.execute('INSERT INTO current_jobs VALUES(?,?,?,NULL)', (sid, job, status))

    def snapshot(self):
        with closing(self.workflow._connect()) as con:
            return [tuple(row) for row in con.execute('SELECT * FROM jobs ORDER BY id')]

    def test_claims_only_requested_job(self):
        before = self.snapshot()
        result = MOD.exact_claim(self.workflow, 'target', 'new-job', 'owner', 4)
        self.assertEqual(result['owner'], 'owner')
        self.assertEqual(result['attempts'], 1)
        self.assertEqual(result['payload']['document']['version'], 4)
        after = self.snapshot()
        self.assertEqual(before[1:], after[1:])

    def test_changed_version_rolls_back(self):
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, 'annotation changed'):
            MOD.exact_claim(self.workflow, 'target', 'new-job', 'owner', 5)
        self.assertEqual(before, self.snapshot())

    def test_running_other_job_not_interrupted(self):
        with closing(self.workflow._connect()) as con, con:
            con.execute("UPDATE jobs SET status='running',owner='other-owner',lease_until=? WHERE id='other-job'", (time.time() + 300,))
        before = self.snapshot()
        with self.assertRaises(MOD.Busy):
            MOD.exact_claim(self.workflow, 'target', 'new-job', 'owner', 4)
        self.assertEqual(before, self.snapshot())

    def test_wrong_session_does_not_claim(self):
        before = self.snapshot()
        with self.assertRaises(RuntimeError):
            MOD.exact_claim(self.workflow, 'other', 'new-job', 'owner', 4)
        self.assertEqual(before, self.snapshot())

    def test_exhausted_or_delayed_job_not_claimed(self):
        for column, value in [('attempts', 3), ('available_at', time.time() + 300)]:
            with self.subTest(column=column):
                with closing(self.workflow._connect()) as con, con:
                    con.execute("UPDATE jobs SET attempts=0, available_at=0 WHERE id='new-job'")
                    con.execute(f"UPDATE jobs SET {column}=? WHERE id='new-job'", (value,))
                before = self.snapshot()
                with self.assertRaises(RuntimeError):
                    MOD.exact_claim(self.workflow, 'target', 'new-job', 'owner', 4)
                self.assertEqual(before, self.snapshot())

    def test_new_payload_has_changed_code_guard(self):
        self.assertIn('_same_approval_across_code_upgrade(prior_payload, payload)', MOD.GUARD_NEW)
        self.assertNotIn('_same_approval_across_code_upgrade', MOD.GUARD_OLD)
        self.assertEqual(MOD.GUARD_NEW.count('job_id, payload = prior["job_id"], prior_payload'), 1)

    def test_readonly_idle_check_retries_only_sqlite_lock_errors(self):
        for code in (5, 6, 5 | (2 << 8)):
            with self.subTest(code=code):
                error = sqlite3.OperationalError('database is locked')
                error.sqlite_errorcode = code
                with patch.object(MOD, 'tasks', side_effect=error), self.assertRaises(MOD.Busy):
                    MOD.require_idle()
        error = sqlite3.OperationalError('no such table: jobs')
        error.sqlite_errorcode = 1
        with patch.object(MOD, 'tasks', side_effect=error), self.assertRaises(sqlite3.OperationalError):
            MOD.require_idle()

    def test_python310_only_exact_lock_messages_retry(self):
        for message in ('database is locked', 'database table is locked'):
            error = sqlite3.OperationalError(message)
            self.assertFalse(hasattr(error, 'sqlite_errorcode'))
            with patch.object(MOD, 'tasks', side_effect=error), self.assertRaises(MOD.Busy):
                MOD.require_idle()
        for message in ('disk I/O error', 'no such table: jobs', 'database is locked: unexpected detail'):
            with patch.object(MOD, 'tasks', side_effect=sqlite3.OperationalError(message)), \
                    self.assertRaises(sqlite3.OperationalError):
                MOD.require_idle()

    def test_recovery_reporting_failure_does_not_strand_jobs_or_worker(self):
        root = Path(self.temp.name)
        operation = root / 'deployment_test'
        operation.mkdir()
        (operation / 'manifest.json').write_text(json.dumps({'launchers': {'worker': '/unused/worker.sh'}}))
        qc = Mock()
        qc.document.side_effect = lambda sid, ref: {'document': {'version': MOD.TARGETS[sid]['document_version']}}
        workflow = Mock()
        workflow.reconcile.side_effect = lambda sid, ref, **kwargs: {'status': 'queued', 'job_id': 'new-' + sid}
        workflow._connect.return_value.execute.return_value.fetchone.return_value = {
            'status': 'succeeded', 'reason': '', 'output_json': '{}'}
        run_job = Mock(return_value=True)
        modules = {
            'qc_store': types.SimpleNamespace(QCStore=Mock(return_value=qc)),
            'qc_workflow': types.SimpleNamespace(QCWorkflow=Mock(return_value=workflow)),
            'qc_conversion_worker': types.SimpleNamespace(run_job=run_job, worker_lock=lambda root: nullcontext()),
        }
        with patch.dict('sys.modules', modules), patch.object(MOD, 'WORKSPACE', root), \
                patch.object(MOD, 'atomic_json', side_effect=OSError('report disk full')), \
                patch.object(MOD, 'exact_claim', return_value={}), \
                patch.object(MOD, 'launch', return_value={'pid': 10}) as launch, \
                patch.object(MOD, 'wrapper_child', return_value={'pid': 11}):
            MOD.recover(operation)
        self.assertEqual(run_job.call_count, 2)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0], ['bash', '/unused/worker.sh'])


class ProcessIdentityTests(unittest.TestCase):
    def setUp(self):
        self.saved = {'pid': 12345, 'starttime': '123', 'state': 'S', 'argv': ['python', 'owned.py']}

    def test_empty_argv_during_exit_is_not_pid_reuse(self):
        with patch.object(MOD, 'proc', return_value={**self.saved, 'argv': []}):
            self.assertIsNone(MOD.alive(self.saved))

    def test_changed_nonempty_argv_fails_closed(self):
        with patch.object(MOD, 'proc', return_value={**self.saved, 'argv': ['python', 'other.py']}):
            with self.assertRaisesRegex(RuntimeError, 'PID command changed'):
                MOD.alive(self.saved)

    def test_pid_reuse_or_zombie_is_not_signalled(self):
        for current in ({**self.saved, 'starttime': '124'}, {**self.saved, 'state': 'Z'}, None):
            with self.subTest(current=current), patch.object(MOD, 'proc', return_value=current), \
                    patch.object(MOD.os, 'kill') as kill:
                MOD.checked_signal(self.saved, signal.SIGTERM)
                kill.assert_not_called()


@unittest.skipUnless(sys.platform.startswith('linux'), 'requires Linux /proc and POSIX signals')
class LinuxOwnedProcessLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='qc-repair-lifecycle-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.processes = []
        self.addCleanup(self.cleanup_owned)

    def spawn(self, args):
        process = subprocess.Popen(args, cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        self.processes.append(process)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            record = MOD.proc(process.pid)
            if record and record['argv'] == args:
                self.assertEqual(os.getpgid(process.pid), process.pid)
                return process, record
            time.sleep(.01)
        self.fail('owned test process failed to start')

    def cleanup_owned(self):
        # Every group here was created by this test using start_new_session;
        # no service discovery or production PID is used.
        for process in self.processes:
            try:
                os.killpg(process.pid, signal.SIGCONT)
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)

    def test_freeze_terminate_owned_children_many_times(self):
        for attempt in range(20):
            with self.subTest(attempt=attempt):
                process, record = self.spawn([sys.executable, '-c', 'import time; time.sleep(30)'])
                MOD.freeze(record)
                self.assertIn(MOD.alive(record)['state'], ('T', 't'))
                MOD.terminate(record, 3)
                process.wait(timeout=3)
                self.assertIsNone(MOD.alive(record))

    def test_freeze_child_and_wrapper_then_terminate_without_respawn(self):
        child_script = self.root / 'dummy_owned_child.py'
        child_script.write_text('import time\ntime.sleep(30)\n')
        wrapper_script = self.root / 'dummy_owned_wrapper.sh'
        wrapper_script.write_text('#!/usr/bin/env bash\nwhile true; do\n'
                                  + shlex.join([sys.executable, str(child_script)]) + '\nsleep 0.01\ndone\n')
        for attempt in range(5):
            with self.subTest(attempt=attempt):
                process, wrapper = self.spawn(['bash', str(wrapper_script)])
                child = MOD.wrapper_child(wrapper, child_script, 3)
                self.assertEqual(os.getpgid(child['pid']), process.pid)
                MOD.freeze(wrapper)
                MOD.freeze(child)
                MOD.terminate(child, 3)
                MOD.terminate(wrapper, 3)
                process.wait(timeout=3)
                self.assertIsNone(MOD.alive(child))
                self.assertIsNone(MOD.alive(wrapper))


if __name__ == '__main__':
    unittest.main()
