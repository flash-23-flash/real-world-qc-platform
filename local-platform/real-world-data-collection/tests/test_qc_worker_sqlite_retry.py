from contextlib import closing
import inspect
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import Mock, patch

import qc_conversion_worker as worker
from test_qc_workflow import WorkflowTest
import deploy_conversion_repairs as deploy


class RetryUnitTests(unittest.TestCase):
    def test_retries_two_transient_locks_without_changing_arguments(self):
        workflow = Mock()
        expected = {'job_id': 'j', 'status': 'running'}
        workflow.reconcile.side_effect = [sqlite3.OperationalError('database is locked'),
                                          sqlite3.OperationalError('database table is locked'), expected]
        payload = {'session_id': 's', 'reference': {'source_ref': 'raw/s'}}
        with patch.object(worker.time, 'sleep') as sleep:
            self.assertIs(worker.reconcile_before_publication(workflow, payload), expected)
        self.assertEqual(workflow.reconcile.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        for call in workflow.reconcile.call_args_list:
            self.assertEqual(call.args, ('s', payload['reference']))

    def test_changed_qc_result_is_not_fabricated_as_running(self):
        for result in ({'job_id': 'new', 'status': 'queued'}, {'job_id': None, 'status': 'blocked'}):
            with self.subTest(result=result):
                workflow = Mock()
                workflow.reconcile.side_effect = [sqlite3.OperationalError('database is locked'), result]
                with patch.object(worker.time, 'sleep'):
                    self.assertIs(worker.reconcile_before_publication(workflow, {'session_id': 's', 'reference': {}}), result)

    def test_nonbusy_and_exhausted_errors_raise(self):
        for message, count in [('no such table: jobs', 1), ('disk I/O error', 1), ('database is locked', 3)]:
            with self.subTest(message=message):
                workflow = Mock()
                workflow.reconcile.side_effect = sqlite3.OperationalError(message)
                with patch.object(worker.time, 'sleep') as sleep, self.assertRaises(sqlite3.OperationalError):
                    worker.reconcile_before_publication(workflow, {'session_id': 's', 'reference': {}})
                self.assertEqual(workflow.reconcile.call_count, count)
                self.assertEqual(sleep.call_count, count - 1)

    def test_deployment_precise_patch_matches_local_function_and_call(self):
        text = Path(worker.__file__).read_text(encoding='utf-8')
        self.assertEqual(inspect.getsource(worker.reconcile_before_publication).rstrip(),
                         deploy.RECONCILE_RETRY_FUNCTION.rstrip())
        original = text.replace(deploy.RECONCILE_RETRY_FUNCTION, '').replace(deploy.RECONCILE_NEW, deploy.RECONCILE_OLD)
        self.assertEqual(deploy.patch_production_worker(original), text)
        with self.assertRaises(RuntimeError):
            deploy.patch_production_worker(text)


class RetryWorkerIntegrationTests(unittest.TestCase):
    setUp = WorkflowTest.setUp
    tearDown = WorkflowTest.tearDown
    approve = WorkflowTest.approve
    queue = WorkflowTest.queue
    fake_runner = WorkflowTest.fake_runner

    def test_transient_lock_after_conversion_publishes_without_rerunning_converter(self):
        self.queue()
        job = self.workflow.claim('worker')
        real = self.workflow.reconcile
        calls = 0

        def reconcile(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise sqlite3.OperationalError('database is locked')
            return real(*args, **kwargs)

        runner = Mock(side_effect=self.fake_runner)
        with patch.object(self.workflow, 'reconcile', side_effect=reconcile), patch.object(worker.time, 'sleep'):
            self.assertTrue(worker.run_job(self.workflow, job, runner))
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(self.qc.document('run1', self.reference)['version'], 1)

    def test_new_human_revision_during_retry_stays_stale_not_published(self):
        self.queue()
        job = self.workflow.claim('worker')
        real = self.workflow.reconcile
        calls = 0

        def reconcile(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.approve(instruction='changed by reviewer')
                raise sqlite3.OperationalError('database is locked')
            return real(*args, **kwargs)

        with patch.object(self.workflow, 'reconcile', side_effect=reconcile), patch.object(worker.time, 'sleep'):
            self.assertFalse(worker.run_job(self.workflow, job, self.fake_runner))
        self.assertEqual(self.qc.document('run1', self.reference)['version'], 2)
        self.assertTrue(list((self.workflow.output_root / '.staging').glob('*/STALE.json')))
        self.assertFalse((self.workflow.output_root / 'ready.json').exists())
        with closing(self.workflow._connect()) as con:
            self.assertEqual(con.execute('SELECT status FROM jobs WHERE id=?', (job['id'],)).fetchone()[0], 'stale')

    def test_exhausted_lock_preserves_failed_stage_and_attempt_history(self):
        self.queue()
        job = self.workflow.claim('worker')
        real = self.workflow.reconcile
        calls = 0

        def reconcile(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise sqlite3.OperationalError('database is locked')
            return real(*args, **kwargs)

        with patch.object(self.workflow, 'reconcile', side_effect=reconcile), patch.object(worker.time, 'sleep'):
            self.assertFalse(worker.run_job(self.workflow, job, self.fake_runner))
        self.assertEqual(calls, 4)  # original admission check, then three bounded retries
        failed = list((self.workflow.output_root / '.staging').glob('*/FAILED.json'))
        self.assertEqual(len(failed), 1)
        self.assertIn('database is locked', json.loads(failed[0].read_text())['error'])
        self.assertEqual(self.qc.document('run1', self.reference)['version'], 1)
        with closing(self.workflow._connect()) as con:
            row = con.execute('SELECT status,attempts,error FROM jobs WHERE id=?', (job['id'],)).fetchone()
            self.assertEqual(tuple(row)[:2], ('queued', 1))
            self.assertIn('database is locked', row['error'])


if __name__ == '__main__':
    unittest.main()
