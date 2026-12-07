import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cpfs_legacy_robot_worker as worker


class LegacyReceiverTests(unittest.TestCase):
    def test_discovery_lists_only_old_robots_and_skips_historical_state_and_disk(self):
        with tempfile.TemporaryDirectory() as temp:
            legacy = Path(temp)
            (legacy / 'raw/381/2026-10-14/existing').mkdir(parents=True)
            calls = []
            def discover(client, bucket, prefix, robot):
                calls.append(robot)
                for sid in ('historical', 'existing', 'fresh'):
                    yield f'{prefix}/raw/{robot}/2026-10-14/{sid}'
            excluded = ['vln-recordings/raw/ex001_robot7/2026-10-14/historical',
                        'vln-recordings/raw/381/2026-10-14/historical']
            result = list(worker.restricted_discovery(discover, worker.ALLOWED_ROBOTS, excluded, legacy)(None, 'bucket', 'vln-recordings'))
            self.assertEqual(calls, ['ex001_robot7', '381'])
            self.assertEqual(result, ['vln-recordings/raw/ex001_robot7/2026-10-14/existing',
                                      'vln-recordings/raw/ex001_robot7/2026-10-14/fresh',
                                      'vln-recordings/raw/381/2026-10-14/fresh'])

    def test_new_robots_and_outside_discovery_results_are_rejected(self):
        for robot in ('613', '431'):
            with self.subTest(robot=robot), self.assertRaises(ValueError):
                worker.restricted_discovery(None, [robot])
        for key in ('vln-recordings/raw/613/date/run', 'vln-recordings/raw/381/../run',
                    'vln-recordings/raw/381/date/run/extra'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                list(worker.restricted_discovery(lambda *args: iter([key]), ['381'])(None, 'bucket', 'vln-recordings'))

    def test_source_mapped_environment_is_removed_only_for_receiver_and_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            state = base / 'workspace/state'
            (state / 'audit').mkdir(parents=True)
            index = state / 'audit/legacy-sessions.json'
            index.write_text(json.dumps({'vln-recordings/raw/381/date/old': {'state': 'retry_wait', 'attempts': 4}}))
            before = index.read_bytes()
            credentials = base / 'credentials.json'
            credentials.write_text(json.dumps({'MINIO_ENDPOINT': 'fixture', 'MINIO_ACCESS_KEY': 'fixture', 'MINIO_SECRET_KEY': 'private-fixture'}))
            credentials.chmod(0o600)
            seen = {}
            def receive():
                seen['sources'] = os.environ.get('VLN_RECORDING_SOURCES_CONFIG')
                seen['argv'] = list(worker.sys.argv)
                seen['discovered'] = list(upstream.completed_keys(None, 'bucket', 'vln-recordings'))
            upstream = SimpleNamespace(completed_keys=lambda client, bucket, prefix, robot: iter([f'{prefix}/raw/{robot}/date/old']),
                                       prepare_raw_timeline=lambda *args: None, main=receive)
            with patch.object(worker, 'APPROVED_DEST', base / 'new'), patch.object(worker, 'APPROVED_WORKSPACE', base / 'workspace'), \
                    patch.object(worker, 'LEGACY_DEST', base / 'old'), patch.object(worker, 'load_worker', return_value=upstream), \
                    patch.object(worker, 'verify_signing_keys'), patch.dict(os.environ, {'VLN_RECORDING_SOURCES_CONFIG': 'existing-source-map'}):
                worker.main(['--dest', str(base / 'new'), '--state-dir', str(state), '--timeline-cache', str(base / 'workspace/cache'),
                             '--timeline-root', str(base / 'runtime'), '--legacy-root', str(base / 'old'),
                             '--legacy-index', str(index), '--credentials-json', str(credentials)])
                self.assertEqual(os.environ['VLN_RECORDING_SOURCES_CONFIG'], 'existing-source-map')
            self.assertIsNone(seen['sources'])
            self.assertNotIn('private-fixture', seen['argv'])
            self.assertEqual(seen['discovered'], ['vln-recordings/raw/ex001_robot7/date/old'])
            self.assertEqual(index.read_bytes(), before)
            self.assertFalse((state / 'sessions.json').exists())

    def test_new_destination_does_not_accept_existing_new_robot_worker_root(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            with patch.object(worker, 'APPROVED_DEST', base / 'legacy'), patch.object(worker, 'APPROVED_WORKSPACE', base / 'workspace'):
                with self.assertRaises(ValueError):
                    worker.validate_locations(base / 'new-robots', base / 'workspace/state', base / 'workspace/cache')

    def test_index_rejects_other_source_and_retains_dash_session_id(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            runtime = base / 'runtime'
            (runtime / '.venv/bin').mkdir(parents=True)
            (runtime / '.venv/bin/python').touch()
            (runtime / 'code').mkdir()
            (runtime / 'code/timeline_index.py').touch()
            index = worker.make_indexer(runtime, base / 'cache', base / 'dest', worker.ALLOWED_ROBOTS)
            with self.assertRaises(ValueError):
                index(base / 'dest/raw/613/date/run')
            with patch.object(worker.subprocess, 'run') as run:
                index(base / 'dest/raw/381/date/-run')
            self.assertIn('--session=-run', run.call_args.args[0])
            self.assertEqual(run.call_args.args[0][run.call_args.args[0].index('--root') + 1], str((base / 'dest').resolve()))


if __name__ == '__main__':
    unittest.main()
