import io
import json
from pathlib import Path
import tempfile
import unittest

from pipeline_common import atomic_json
from robot_return_worker import freeze_manifest, ready_sessions, upload
from cpfs_pipeline_worker import completed_keys


class Client:
    def __init__(self):
        self.keys = []
        self.data = {}
        self.fail = None
        self.metadata = {}

    def fput_object(self, bucket, key, path, **kwargs):
        self.put_object(bucket, key, io.BytesIO(Path(path).read_bytes()), Path(path).stat().st_size)
        self.metadata[key] = {'x-amz-meta-' + name: value for name, value in kwargs.get('metadata', {}).items()}
        if kwargs.get('progress'):
            kwargs['progress'].update(Path(path).stat().st_size)

    def stat_object(self, bucket, key):
        if key not in self.data:
            exc = IOError('missing fixture object')
            exc.code = 'NoSuchKey'
            raise exc
        return type('Head', (), {'size': len(self.data[key]), 'metadata': self.metadata.get(key, {})})

    def put_object(self, bucket, key, data, length, **kwargs):
        if self.fail and key.endswith(self.fail):
            raise IOError('test interrupted transport')
        self.keys.append(key)
        self.data[key] = data.read()

    def list_objects(self, bucket, prefix, recursive):
        return [type('Obj', (), {'object_name': key}) for key in self.keys]


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.session = self.root / 'robot/2026-09-21/run_test'
        (self.session / 'raw/bag').mkdir(parents=True)
        (self.session / 'raw/bag/metadata.yaml').write_text('test fixture, not a ROS bag')
        (self.session / 'raw/bag/bag_0.mcap').write_bytes(b'\x89MCAP0\r\nfixture\x89MCAP0\r\n')
        atomic_json(self.session / 'episode.json', {'robot_id': 'robot', 'episode_id': 'run_test',
                    'recording_status': 'completed', 'ended_at': '2026-09-22T00:00:00+00:00'})
        atomic_json(self.session / 'LOCAL_READY', {'return_contract': 'vln-raw-first-1'})

    def tearDown(self):
        self.temp.cleanup()

    def test_manifest_excludes_status_logs_and_credentials(self):
        atomic_json(self.session / 'credentials.json', {'secret': 'not-an-actual-secret'})
        atomic_json(self.session / 'return_status.json', {'state': 'uploading'})
        (self.session / 'derive.log').touch()
        _, manifest, _ = freeze_manifest(self.session, self.root, 'vln-recordings')
        self.assertEqual({x['path'] for x in manifest['files']}, {'episode.json', 'raw/bag/metadata.yaml', 'raw/bag/bag_0.mcap'})

    def test_immutable_manifest(self):
        freeze_manifest(self.session, self.root, 'vln-recordings')
        (self.session / 'raw/bag/metadata.yaml').write_text('changed')
        with self.assertRaises(ValueError):
            freeze_manifest(self.session, self.root, 'vln-recordings')

    def test_upload_marker_last(self):
        client = Client()
        key = upload(self.session, self.root, client, 'bucket', 'vln-recordings')
        self.assertEqual(client.keys[-1], key + '/_SUCCESS')
        self.assertEqual(client.keys[-2], key + '/manifest.json')
        self.assertEqual(len(list(ready_sessions(self.root))), 1)

    def test_failure_no_marker_and_retry(self):
        client = Client()
        client.fail = 'metadata.yaml'
        with self.assertRaises(IOError):
            upload(self.session, self.root, client, 'bucket', 'vln-recordings')
        self.assertFalse(any(x.endswith('/_SUCCESS') for x in client.keys))
        client.fail = None
        upload(self.session, self.root, client, 'bucket', 'vln-recordings')
        self.assertTrue(client.keys[-1].endswith('/_SUCCESS'))

    def test_identity_mismatch(self):
        atomic_json(self.session / 'episode.json', {'robot_id': 'other', 'episode_id': 'run_test'})
        with self.assertRaises(ValueError):
            freeze_manifest(self.session, self.root, 'vln-recordings')

    def test_discover_scope(self):
        client = Client()
        client.keys = ['vln-recordings/raw/robot/date/run/_SUCCESS',
                       'vln-recordings/raw/other/date/run/_SUCCESS',
                       'vln-recordings/raw/robot/date/run/raw/_SUCCESS',
                       'vln-recordings/raw/robot/date/run/file']
        self.assertEqual(list(completed_keys(client, 'bucket', 'vln-recordings', 'robot')),
                         ['vln-recordings/raw/robot/date/run'])


if __name__ == '__main__':
    unittest.main()
