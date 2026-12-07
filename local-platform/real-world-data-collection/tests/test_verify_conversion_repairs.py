import hashlib
import importlib.util
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

import pyarrow as pa
import pyarrow.parquet as pq


SPEC = importlib.util.spec_from_file_location('verify_repairs', Path(__file__).with_name('verify_conversion_repairs.py'))
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.raw, self.qc, self.output, self.code = (self.base / name for name in ('raw', 'qc', 'output', 'code'))
        for path in (self.raw, self.qc, self.output, self.code):
            path.mkdir()
        self.sid = 'example'
        self.session = self.raw / 'robot/date/example'
        (self.session / 'raw/bag').mkdir(parents=True)
        (self.session / 'episode.json').write_text('{}')
        self.bag = self.session / 'raw/bag/bag_0.mcap'
        self.bag.write_bytes(b'raw recording bytes')
        stat = self.bag.stat()
        self.source = {'source_ref': 'robot/date/example', 'source_episode_sha256': hashlib.sha256(b'{}').hexdigest(),
                       'files': [{'path': 'raw/bag/bag_0.mcap', 'bytes': stat.st_size, 'mtime_ns': stat.st_mtime_ns}],
                       'fingerprint': hashlib.sha256(f'raw/bag/bag_0.mcap\0{stat.st_size}\0{stat.st_mtime_ns}'.encode()).hexdigest()}
        converter = self.code / 'mcap_to_internnav.py'
        converter.write_bytes(b'# converter')
        self.document = {'version': 4, 'operator': 'original reviewer', 'segments': [{'task_type': 'PointNav'}]}
        self.payload = {'source': self.source, 'document': self.document, 'report': {'revision': 'original'},
                        'config': {'export_schema': 'internnav-v2.1'},
                        'converter_sha256': hashlib.sha256(converter.read_bytes()).hexdigest(),
                        'converter_dependencies': {'test': 'hash'}}
        self.dataset = self.output / 'PointNav/20261007/example'
        for relative in ('data/chunk-000', 'meta'):
            (self.dataset / relative).mkdir(parents=True)
        cameras = [{'name': 'camera_' + kind + '_front_color_optical_frame', 'pose_available': True}
                   for kind in ('head', 'chassis')]
        self.write_json(self.dataset / 'meta/camera_config.json', {'cameras': cameras})
        self.names = [camera['name'] for camera in cameras]
        self.write_poses()
        self.datasets = [{'path': str(self.dataset), 'task_type': 'PointNav', 'frame_count': 2,
                          'export_schema': 'internnav-v2.1', 'training_ready': True}]
        self.manifest = {'job_id': 'new', 'datasets': self.datasets,
                         'source_files': [{**self.source['files'][0], 'sha256': hashlib.sha256(self.bag.read_bytes()).hexdigest()}]}
        self.write_json(self.output / 'manifest.json', self.manifest)
        self.result = {'manifest': str(self.output / 'manifest.json'), 'datasets': self.datasets, 'training_ready': True}
        self.ready = {'session_id': self.sid, 'job_id': 'new', **self.result}
        self.write_json(self.output / 'ready.json', {'recordings': [self.ready]})
        self.write_json(self.dataset / 'qc_export.json', {'job_id': 'new', 'session_id': self.sid, 'qc_document_version': 4})
        self.expected = {'old_job': 'old', 'version': 4}
        with closing(sqlite3.connect(self.qc / 'workflow.sqlite3')) as con, con:
            con.executescript('CREATE TABLE jobs(id TEXT, session_id TEXT, status TEXT,payload_json TEXT,output_json TEXT);'
                             'CREATE TABLE current_jobs(session_id TEXT,job_id TEXT,status TEXT,reason TEXT);')
            con.execute('INSERT INTO jobs VALUES(?,?,?,?,?)', ('old', self.sid, 'stale', json.dumps(self.payload), None))
            con.execute('INSERT INTO jobs VALUES(?,?,?,?,?)', ('new', self.sid, 'succeeded', json.dumps(self.payload), json.dumps(self.result)))
            con.execute('INSERT INTO current_jobs VALUES(?,?,?,?)', (self.sid, 'new', 'succeeded', ''))
        with closing(sqlite3.connect(self.qc / 'qc.sqlite3')) as con, con:
            con.execute('CREATE TABLE documents(session_id TEXT,version INTEGER,body_json TEXT)')
            con.execute('INSERT INTO documents VALUES(?,?,?)', (self.sid, 4, json.dumps(self.document)))

    @staticmethod
    def write_json(path, value):
        path.write_text(json.dumps(value), encoding='utf-8')

    def write_poses(self, missing=False):
        matrix = [[1., 0, 0, 0], [0, 1., 0, 0], [0, 0, 1., 0], [0, 0, 0, 1.]]
        data = {'pose.' + name: [matrix, matrix] for name in self.names}
        if missing:
            data['pose.' + self.names[0]] = [matrix, [[None] * 4 for _ in range(4)]]
        pq.write_table(pa.table(data), self.dataset / 'data/chunk-000/episode_000000.parquet')

    def verify(self, **kwargs):
        def validate_export(path, schema):
            self.assertEqual(path, self.dataset)
            self.assertEqual(schema, 'internnav-v2.1')
            return {'frame_count': 2, 'export_schema': schema, 'quality': {
                'sync_ratio': 1., 'usable_ratio': 1., 'dropped_frames': 0}}
        return MOD.verify_target(self.sid, self.expected, self.code, validate_export, 'internnav-v2.1',
                                 {'test': 'hash'}, qc=self.qc, root=self.raw, output_root=self.output, **kwargs)

    def test_readonly_success_checks_schema_source_and_finite_cameras(self):
        before = {path: path.read_bytes() for path in self.base.rglob('*') if path.is_file()}
        result = self.verify(hash_source=True)
        self.assertTrue(result['ok'])
        self.assertTrue(result['source_byte_hash_checked'])
        self.assertEqual(result['datasets'][0]['head_finite_pose_frames'], 2)
        self.assertEqual(result['datasets'][0]['chassis_finite_pose_frames'], 2)
        self.assertEqual(before, {path: path.read_bytes() for path in self.base.rglob('*') if path.is_file()})

    def test_human_changes_not_silently_accepted(self):
        with closing(sqlite3.connect(self.qc / 'qc.sqlite3')) as con, con:
            con.execute('UPDATE documents SET body_json=?', (json.dumps({**self.document, 'operator': 'someone else'}),))
        with self.assertRaisesRegex(ValueError, 'annotation body changed'):
            self.verify()

    def test_ready_wrong_job_rejected(self):
        self.write_json(self.output / 'ready.json', {'recordings': [{**self.ready, 'job_id': 'unexpected'}]})
        with self.assertRaisesRegex(ValueError, 'another target job'):
            self.verify()

    def test_null_head_pose_rejected(self):
        self.write_poses(missing=True)
        with self.assertRaisesRegex(ValueError, 'head poses contain null'):
            self.verify()

    def test_source_stat_change_rejected(self):
        self.bag.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'file list/size/mtime changed'):
            self.verify()

    def test_source_escape_rejected(self):
        with self.assertRaisesRegex(ValueError, 'escapes protected root'):
            MOD.verify_source(self.sid, {**self.source, 'source_ref': '..'}, self.raw)

    def test_missing_database_not_created(self):
        path = self.qc / 'not-created.sqlite3'
        with self.assertRaises(FileNotFoundError):
            MOD.read_db(path)
        self.assertFalse(path.exists())

    def test_wrong_full_byte_digest_rejected(self):
        self.manifest['source_files'][0]['sha256'] = '0' * 64
        self.write_json(self.output / 'manifest.json', self.manifest)
        with self.assertRaisesRegex(ValueError, 'source byte hash differs'):
            self.verify(hash_source=True)


if __name__ == '__main__':
    unittest.main()
