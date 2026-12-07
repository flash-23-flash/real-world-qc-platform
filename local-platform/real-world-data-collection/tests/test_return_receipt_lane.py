"""Offline concurrency tests: slow uploads must not postpone verified cleanup."""
import json
import logging
import threading
import time
import unittest
from unittest.mock import patch

from pipeline_common import atomic_json, read_json
from robot_archive_safety import CONTRACT
import robot_return_worker as worker
import test_return_policy_v2 as fixtures


class ReceiptLaneTest(unittest.TestCase):
    setUp = fixtures.ReturnPolicyTest.setUp
    tearDown = fixtures.ReturnPolicyTest.tearDown
    frozen = fixtures.ReturnPolicyTest.frozen
    receipt = fixtures.ReturnPolicyTest.receipt
    simulated_unlink = staticmethod(fixtures.ReturnPolicyTest.simulated_unlink)

    def test_receipt_only_never_enrolls_or_uploads_a_session(self):
        for state in (None, 'queued', 'pending', 'hashing', 'uploading', 'cleaned', 'error'):
            with self.subTest(state=state):
                atomic_json(self.session / 'return_status.json', {'state': state})
                with patch.object(worker, 'freeze_manifest') as freeze, \
                        patch.object(worker, 'upload') as upload, \
                        patch.object(worker, 'fetch_receipt') as receipt:
                    worker.process(self.session, self.args, self.client, receipt_only=True)
                freeze.assert_not_called()
                upload.assert_not_called()
                receipt.assert_not_called()
        self.assertFalse(self.client.puts)

    def test_missing_receipt_never_repairs_upload_in_receipt_lane(self):
        worker.process(self.session, self.args, self.client)
        self.client.objects.clear()  # A lost remote object belongs to the upload lane.
        with patch.object(worker, 'freeze_manifest') as freeze, \
                patch.object(worker, 'upload') as upload, \
                patch.object(worker, 'upload_needs_repair') as repair:
            worker.process(self.session, self.args, self.client, receipt_only=True)
        freeze.assert_not_called()
        repair.assert_not_called()
        upload.assert_not_called()
        self.assertEqual(read_json(self.session / 'return_status.json')['state'], 'awaiting_cpfs')
        self.assertTrue((self.session / 'raw/bag/bag_0.mcap').is_file())

    def test_bad_signed_receipt_never_deletes(self):
        worker.process(self.session, self.args, self.client)
        key, manifest, _ = self.frozen()
        envelope = self.receipt(manifest)
        envelope['signature'] = 'tampered'
        self.client.objects[key + '/_CPFS_VERIFIED.json'] = json.dumps(envelope).encode()
        with patch('robot_verified_cleanup.unlink_exact_file') as unlink:
            worker.process(self.session, self.args, self.client, receipt_only=True)
        unlink.assert_not_called()
        self.assertTrue(read_json(self.session / 'return_status.json')['manual_review_required'])

    def test_changed_source_with_valid_receipt_is_not_deleted(self):
        worker.process(self.session, self.args, self.client)
        key, manifest, _ = self.frozen()
        self.client.objects[key + '/_CPFS_VERIFIED.json'] = json.dumps(self.receipt(manifest)).encode()
        (self.session / 'raw/bag/bag_0.mcap').write_bytes(b'changed source')
        with patch('robot_verified_cleanup.unlink_exact_file') as unlink:
            worker.process(self.session, self.args, self.client, receipt_only=True)
        unlink.assert_not_called()
        self.assertTrue(read_json(self.session / 'return_status.json')['manual_review_required'])

    def test_receipt_lane_checks_frozen_manifest_identity(self):
        worker.process(self.session, self.args, self.client)
        _, manifest, _ = self.frozen()
        manifest['upload']['remote_root'] = 'unrelated/robot/recording'
        atomic_json(self.session / 'manifest.json', manifest)
        with patch.object(worker, 'fetch_receipt') as receipt:
            worker.process(self.session, self.args, self.client, receipt_only=True)
        receipt.assert_not_called()
        self.assertTrue(read_json(self.session / 'return_status.json')['manual_review_required'])

    def test_rechecks_completed_state_after_lease_acquired(self):
        from recorder_runtime import SessionLease
        worker.process(self.session, self.args, self.client)
        original = SessionLease.acquire

        def acquire_and_complete(lease):
            original(lease)
            atomic_json(self.session / 'return_status.json', {'state': 'cleaned', 'sentinel': 123})

        with patch.object(SessionLease, 'acquire', acquire_and_complete), \
                patch.object(worker, 'fetch_receipt') as receipt:
            worker.process(self.session, self.args, self.client, receipt_only=True)
        receipt.assert_not_called()
        self.assertEqual(read_json(self.session / 'return_status.json'), {'state': 'cleaned', 'sentinel': 123})

    def test_retry_gate_and_manual_review_stay_in_force(self):
        worker.process(self.session, self.args, self.client)
        for extra in ({'retry_after_epoch': time.time() + 1000}, {'manual_review_required': True}):
            atomic_json(self.session / 'return_status.json', {'state': 'awaiting_cpfs', **extra})
            with patch.object(worker, 'fetch_receipt') as receipt:
                worker.process(self.session, self.args, self.client, receipt_only=True)
            receipt.assert_not_called()

    def test_retry_wait_with_committed_upload_is_eligible(self):
        worker.process(self.session, self.args, self.client)
        key, manifest, _ = self.frozen()
        self.client.objects[key + '/_CPFS_VERIFIED.json'] = json.dumps(self.receipt(manifest)).encode()
        atomic_json(self.session / 'return_status.json', {'state': 'retry_wait', 'retry_after_epoch': 0})
        with patch('robot_verified_cleanup.unlink_exact_file', self.simulated_unlink):
            worker.process(self.session, self.args, self.client, receipt_only=True)
        self.assertEqual(read_json(self.session / 'return_status.json')['state'], 'cleaned')

    def test_slow_upload_does_not_block_signed_receipt_cleanup(self):
        worker.process(self.session, self.args, self.client)
        key, manifest, _ = self.frozen()
        self.client.objects[key + '/_CPFS_VERIFIED.json'] = json.dumps(self.receipt(manifest)).encode()
        other = self.output / 'robot/date/run_2'
        (other / 'raw/bag').mkdir(parents=True)
        for filename in ('bag_0.mcap', 'metadata.yaml'):
            (other / 'raw/bag' / filename).write_bytes((self.session / 'raw/bag' / filename).read_bytes())
        episode = read_json(self.session / 'episode.json')
        episode['episode_id'] = 'run_2'
        atomic_json(other / 'episode.json', episode)
        atomic_json(other / 'LOCAL_READY', {'return_contract': CONTRACT, 'episode_id': 'run_2'})

        started, finish_upload, stopped = threading.Event(), threading.Event(), threading.Event()
        errors = []
        original_upload = worker.upload
        receipt_client = fixtures.FakeMinio()
        receipt_client.objects = self.client.objects
        receipt_client.metadata = self.client.metadata
        factory_calls = []

        def slow_upload(session, *args, **kwargs):
            self.assertEqual(session, other)
            started.set()
            if not finish_upload.wait(10):
                raise RuntimeError('test upload was not released')
            return original_upload(session, *args, **kwargs)

        def upload_target():
            try:
                worker.process(other, self.args, self.client)
            except BaseException as exc:
                errors.append(exc)

        def receipt_factory():
            factory_calls.append(True)
            return receipt_client

        self.args.poll = 0.05
        uploader = threading.Thread(target=upload_target)
        poller = threading.Thread(target=worker.run_receipt_poller,
                                  args=(self.args, self.root, stopped, logging.getLogger('receipt-lane-test')),
                                  kwargs={'client_factory': receipt_factory})
        with patch.object(worker, 'upload', slow_upload), \
                patch('robot_verified_cleanup.unlink_exact_file', self.simulated_unlink):
            try:
                uploader.start()
                self.assertTrue(started.wait(3), 'fixture upload did not start')
                poller.start()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if read_json(self.session / 'return_status.json').get('state') == 'cleaned':
                        break
                    stopped.wait(0.02)
                self.assertEqual(read_json(self.session / 'return_status.json')['state'], 'cleaned')
                self.assertTrue(uploader.is_alive(), 'upload should still be blocked')
                self.assertFalse(finish_upload.is_set())
                self.assertFalse(receipt_client.puts, 'receipt client must never upload')
                self.assertEqual(factory_calls, [True])
            finally:
                stopped.set()
                if poller.ident is not None:
                    poller.join(5)
                finish_upload.set()
                uploader.join(5)
        self.assertFalse(poller.is_alive())
        self.assertFalse(uploader.is_alive())
        self.assertFalse(errors)
        self.assertTrue((other / 'raw/bag/bag_0.mcap').is_file())
        self.assertEqual(read_json(self.root / 'logs/receipt_runtime.json')['state'], 'stopped')
        self.assertFalse((self.root / 'logs/return_runtime.json').exists())

    def test_client_initialization_failure_is_retried(self):
        class Event:
            stopped = False
            waits = []

            def is_set(event):
                return event.stopped

            def wait(event, seconds):
                event.waits.append(seconds)

        stopped = Event()
        calls = []

        def factory():
            calls.append(True)
            if len(calls) == 1:
                raise OSError('temporary client initialization failure')
            stopped.stopped = True
            return fixtures.FakeMinio()

        self.args.poll = 0.05
        worker.run_receipt_poller(self.args, self.root, stopped, logging.getLogger('receipt-lane-test'),
                                  client_factory=factory)
        self.assertEqual(len(calls), 2)
        self.assertEqual(stopped.waits, [5.0])


if __name__ == '__main__':
    unittest.main()
