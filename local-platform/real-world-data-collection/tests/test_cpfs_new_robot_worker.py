import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cpfs_new_robot_worker as worker


class NewRobotReceiverTests(unittest.TestCase):
    def test_receipt_success_does_not_sleep_or_retry(self):
        receipt = object()
        publisher = Mock(return_value=receipt)
        sleep, emit = Mock(), Mock()
        wrapped = worker.retry_receipt_once(publisher, sleep=sleep, emit=emit)
        self.assertIs(wrapped('client', 'bucket', progress='progress'), receipt)
        publisher.assert_called_once_with('client', 'bucket', progress='progress')
        sleep.assert_not_called()
        emit.assert_not_called()

    def test_receipt_value_error_repeats_original_full_verifier_once(self):
        receipt = object()
        publisher = Mock(side_effect=[ValueError('payload identity changed before verification'), receipt])
        sleep, emit = Mock(), Mock()
        wrapped = worker.retry_receipt_once(publisher, sleep=sleep, emit=emit)
        self.assertIs(wrapped('client', 'bucket', progress='progress'), receipt)
        self.assertEqual(publisher.call_count, 2)
        self.assertEqual(publisher.call_args_list[0], publisher.call_args_list[1])
        sleep.assert_called_once_with(2.0)
        self.assertIn('CPFS_RECEIPT_VERIFY_RETRY', emit.call_args.args[0])

    def test_receipt_second_validation_failure_propagates_without_third_attempt(self):
        final_error = ValueError('size/SHA256 mismatch: raw/bag/bag_0.mcap')
        publisher = Mock(side_effect=[ValueError('first failure'), final_error])
        sleep, emit = Mock(), Mock()
        wrapped = worker.retry_receipt_once(publisher, sleep=sleep, emit=emit)
        with self.assertRaises(ValueError) as caught:
            wrapped('client', 'bucket')
        self.assertIs(caught.exception, final_error)
        self.assertEqual(publisher.call_count, 2)
        sleep.assert_called_once_with(2.0)
        self.assertEqual(emit.call_count, 2)
        self.assertIn('CPFS_RECEIPT_VERIFY_FAILED', emit.call_args.args[0])

    def test_receipt_nonvalidation_errors_are_not_locally_retried(self):
        for error in (OSError('storage error'), RuntimeError('SDK error')):
            with self.subTest(type=type(error).__name__):
                publisher = Mock(side_effect=error)
                sleep, emit = Mock(), Mock()
                wrapped = worker.retry_receipt_once(publisher, sleep=sleep, emit=emit)
                with self.assertRaises(type(error)) as caught:
                    wrapped('client')
                self.assertIs(caught.exception, error)
                publisher.assert_called_once_with('client')
                sleep.assert_not_called()
                emit.assert_not_called()

    def test_receipt_retry_delay_is_bounded(self):
        for delay in (-1, 10.1, float('inf'), float('nan')):
            with self.subTest(delay=delay), self.assertRaises(ValueError):
                worker.retry_receipt_once(Mock(), delay_seconds=delay)

    def test_receipt_error_diagnostic_redacts_secrets_and_limits_length(self):
        error = ValueError('first\nMINIO_SECRET_KEY=secret-value access_key=inline-key token=inline-token ' + 'x' * 400)
        publisher = Mock(side_effect=[error, object()])
        messages = []
        with patch.dict(os.environ, {'MINIO_SECRET_KEY': 'secret-value'}):
            worker.retry_receipt_once(publisher, sleep=Mock(), emit=messages.append)('client')
        diagnostic = messages[0].split(' ', 1)[1]
        self.assertLessEqual(len(diagnostic), 240)
        for secret in ('secret-value', 'inline-key', 'inline-token', '\n'):
            self.assertNotIn(secret, diagnostic)
        self.assertIn('<redacted>', diagnostic)

    def test_discovery_never_lists_historical_robots(self):
        calls = []
        def discover(client, bucket, prefix, robot):
            calls.append(robot)
            yield f'{prefix}/raw/{robot}/2026-10-13/run'
        actual = list(worker.restricted_discovery(discover, ['613', '431', '613'])(None, 'bucket', 'vln-recordings'))
        self.assertEqual(calls, ['613', '431'])
        self.assertEqual(len(actual), 2)

    def test_discovery_rejects_other_robots_and_escaped_results(self):
        with self.assertRaises(ValueError):
            worker.restricted_discovery(None, ['381'])
        for key in ('vln-recordings/raw/381/2026-10-13/run',
                    'vln-recordings/raw/613/../run',
                    'vln-recordings/raw/613/2026-10-13/run/extra'):
            discover = lambda *args: iter([key])
            with self.subTest(key=key), self.assertRaises(ValueError):
                list(worker.restricted_discovery(discover, ['613'])(None, 'bucket', 'vln-recordings'))

    def test_discovery_rejects_secondary_filter(self):
        discover = worker.restricted_discovery(lambda *args: iter([]), ['613'])
        with self.assertRaises(ValueError):
            list(discover(None, 'bucket', 'vln-recordings', 'ex001_robot7'))

    def test_locations_reject_other_destinations_and_nested_state_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            with patch.object(worker, 'APPROVED_DEST', base / 'shared'), patch.object(worker, 'APPROVED_WORKSPACE', base / 'workspace'):
                args = (base / 'shared', base / 'workspace/state', base / 'workspace/cache')
                self.assertEqual(worker.validate_locations(*args), tuple(p.resolve() for p in args))
                for bad in [(base / 'old', args[1], args[2]),
                            (args[0], base / 'elsewhere', args[2]),
                            (args[0], args[1], args[1] / 'cache')]:
                    with self.subTest(paths=bad), self.assertRaises(ValueError):
                        worker.validate_locations(*bad)

    def test_existing_state_must_not_contain_historical_robots(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            worker.validate_existing_state(state, 'vln-recordings', ['613', '431'])
            (state / 'sessions.json').write_text(json.dumps({'vln-recordings/raw/381/date/run': {}}))
            with self.assertRaises(ValueError):
                worker.validate_existing_state(state, 'vln-recordings', ['613', '431'])

    def test_index_source_rejects_nonregistered_robot(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            index = worker.make_indexer(base / 'runtime', base / 'cache', base / 'rawroot', ['613', '431'])
            for path in [base / 'rawroot/raw/381/date/run', base / 'outside/raw/613/date/run']:
                with self.subTest(path=path), self.assertRaises(ValueError):
                    index(path)

    def test_index_uses_explicit_writable_cache_and_safe_session_argument(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            runtime = base / 'runtime'
            (runtime / '.venv/bin').mkdir(parents=True)
            (runtime / 'code').mkdir()
            (runtime / '.venv/bin/python').touch()
            (runtime / 'code/timeline_index.py').touch()
            with patch.object(worker.subprocess, 'run') as run:
                index = worker.make_indexer(runtime, base / 'cache', base / 'rawroot', ['613'])
                index(base / 'rawroot/raw/613/2026-10-13/-dash-start-id')
            command = run.call_args.args[0]
            self.assertIn('--session=-dash-start-id', command)
            self.assertEqual(command[command.index('--cache') + 1], str((base / 'cache').resolve()))
            self.assertTrue(run.call_args.kwargs['check'])

    def test_main_reuses_original_worker_and_restores_patches_on_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            credentials = base / 'credentials.json'
            credentials.write_text(json.dumps({'MINIO_ENDPOINT': 'endpoint', 'MINIO_ACCESS_KEY': 'test-access',
                                               'MINIO_SECRET_KEY': 'test-secret'}))
            credentials.chmod(0o600)
            original_discovery = lambda *args: iter([])
            original_indexer = lambda *args: None
            original_publisher = lambda *args: None
            captured = {}
            def main():
                captured['argv'] = list(worker.sys.argv)
                captured['secret_set'] = os.environ.get('MINIO_SECRET_KEY') == 'test-secret'
                captured['publisher_wrapped'] = upstream.publish_receipt is not original_publisher
                raise RuntimeError('deliberate test stop')
            upstream = SimpleNamespace(completed_keys=original_discovery, prepare_raw_timeline=original_indexer,
                                       publish_receipt=original_publisher, main=main)
            original_argv = worker.sys.argv
            original_secret = os.environ.get('MINIO_SECRET_KEY')
            with patch.object(worker, 'APPROVED_DEST', base / 'shared'), patch.object(worker, 'APPROVED_WORKSPACE', base / 'workspace'), \
                    patch.object(worker, 'load_worker', return_value=upstream), patch.object(worker, 'verify_signing_keys'), \
                    self.assertRaisesRegex(RuntimeError, 'deliberate test stop'):
                worker.main(['--dest', str(base / 'shared'), '--state-dir', str(base / 'workspace/state'),
                             '--timeline-cache', str(base / 'workspace/cache'), '--timeline-root', str(base / 'runtime'),
                             '--credentials-json', str(credentials), '--once'])
            self.assertIn('--robot-id=', captured['argv'])
            self.assertIn('--once', captured['argv'])
            self.assertNotIn('test-secret', captured['argv'])
            self.assertTrue(captured['secret_set'])
            self.assertTrue(captured['publisher_wrapped'])
            self.assertIs(worker.sys.argv, original_argv)
            self.assertEqual(os.environ.get('MINIO_SECRET_KEY'), original_secret)
            self.assertIs(upstream.completed_keys, original_discovery)
            self.assertIs(upstream.prepare_raw_timeline, original_indexer)
            self.assertIs(upstream.publish_receipt, original_publisher)


if __name__ == '__main__':
    unittest.main()
