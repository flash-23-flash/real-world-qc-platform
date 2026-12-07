"""One human-confirmation request -> real MCAP conversion -> correct task folder."""
import hashlib
import json
from pathlib import Path
import unittest

from qc_conversion_worker import run_job
from qc_workflow import QCWorkflow
from test_mcap_to_episode import _make_integration_session
from test_qc_complete import annotation_tags
import test_qc_workflow as fixtures


class CompleteConversionTests(unittest.TestCase):
    setUp = fixtures.WorkflowTest.setUp
    tearDown = fixtures.WorkflowTest.tearDown

    def check_task(self, task, relaxed=False):
        workflow = QCWorkflow(self.qc, self.root / 'episodes', export_date='20261007')
        session, _ = _make_integration_session(self.raw)
        metadata_path = session / 'episode.json'
        metadata = json.loads(metadata_path.read_text(encoding='utf-8'))
        metadata['started_at'] = '2026-10-07T04:00:00Z'
        metadata_path.write_text(json.dumps(metadata), encoding='utf-8')
        sid = session.name
        reference = workflow._reference(sid, session.relative_to(self.raw).as_posix())
        source = workflow._source(sid, reference)
        before = hashlib.sha256((session / 'raw/bag/fixture.mcap').read_bytes()).hexdigest()
        report = self.qc.save_report(sid, {
            'mode': 'full', 'overall_status': 'needs_review', 'duration_s': 0.202,
            'source_fingerprint': source['fingerprint'],
            'source_episode_sha256': reference['source_episode_sha256'],
            'checks': [{'name': 'fixture_integrity', 'status': 'pass'}],
            'manual_checks': [{'name': 'visual', 'status': 'needs_review'}],
        })
        segment = {'id': 'nav-fixture', 'task_type': task, 'instruction': 'Go to the chair',
                   'tags': annotation_tags(),
                   'nav_start': 0.1, 'nav_stop': 0.202, 'quality': 'normal',
                   'collision': False, 'stalled': False, 'non_optimal_path': False}
        if task == 'ObjectNav':
            segment.update(category_id=7, category='Chair', stop_object_visible=True, stop_reachable=True)
        if relaxed:
            segment.update(quality='flawed', collision=True, stalled=None, non_optimal_path=True,
                           manu_start=0, manu_stop=0, dynamic_obstacle_count=None,
                           static_obstacle_count=None, stop_object_visible=False, stop_reachable=False)
        result = workflow.complete(sid, {
            'expected_version': 0, 'report_revision': report['report_revision'],
            'reviewer': 'isolated-fixture-reviewer', 'confirm': True,
            'document': {'status': 'draft', 'tag_schema_version': 1, 'segments': [segment]},
        }, reference)
        self.assertTrue(result['qc_completed'])
        self.assertEqual(result['workflow']['status'], 'queued')
        job = workflow.claim('isolated-integration-worker')
        self.assertTrue(run_job(workflow, job))
        ready = json.loads((workflow.output_root / 'ready.json').read_text(encoding='utf-8'))
        dataset = Path(ready['recordings'][0]['datasets'][0]['path'])
        self.assertEqual(dataset.parent, workflow.output_root / task / '20261007')
        self.assertTrue((dataset / 'data/chunk-000/episode_000000.parquet').is_file())
        self.assertTrue(any((dataset / 'videos').rglob('*.jpg')))
        self.assertTrue(any((dataset / 'videos').rglob('*.png')))
        row = workflow.board([{'id': sid}])['assignments'][0]
        self.assertTrue(row['qc_completed'])
        self.assertEqual(row['conversion']['status'], 'succeeded')
        self.assertEqual(before, hashlib.sha256((session / 'raw/bag/fixture.mcap').read_bytes()).hexdigest())

    def test_pointnav_complete_exports_to_pointnav(self):
        self.check_task('PointNav')

    def test_objectnav_complete_exports_to_objectnav(self):
        self.check_task('ObjectNav')

    def test_relaxed_human_confirmation_still_runs_real_conversion(self):
        self.check_task('ObjectNav', relaxed=True)

    def test_short_stationary_human_confirmed_segment_exports_production_schema(self):
        from test_mcap_to_internnav import make_session
        from internnav_validation import validate_export
        import pyarrow.parquet as pq
        workflow = QCWorkflow(self.qc, self.root / 'episodes',
                              Path(__file__).with_name('mcap_to_internnav.py'), export_date='20261007')
        session, _ = make_session(self.raw, stationary=True, duration=1.0)
        metadata_path = session / 'episode.json'
        metadata = json.loads(metadata_path.read_text(encoding='utf-8'))
        metadata['started_at'] = '2026-10-07T04:00:00Z'
        metadata_path.write_text(json.dumps(metadata), encoding='utf-8')
        sid = session.name
        reference = workflow._reference(sid, session.relative_to(self.raw).as_posix())
        source = workflow._source(sid, reference)
        before = hashlib.sha256((session / 'raw/bag/fixture.mcap').read_bytes()).hexdigest()
        report = self.qc.save_report(sid, {
            'mode': 'full', 'overall_status': 'needs_review', 'duration_s': 1.01,
            'source_fingerprint': source['fingerprint'],
            'source_episode_sha256': reference['source_episode_sha256'],
            'checks': [{'name': 'mcap_boundary', 'status': 'pass'},
                       {'name': 'frame_rate', 'status': 'needs_review', 'message': 'no baseline'}],
            'manual_checks': [{'name': 'visual', 'status': 'needs_review'}],
        })
        segment = {'id': 'short-nav', 'task_type': 'PointNav', 'instruction': 'Inspect this stopping point',
                   'tags': annotation_tags(),
                   'nav_start': 0.01, 'nav_stop': 1.01, 'quality': 'pending',
                   'manu_start': 0, 'manu_stop': 0,
                   'review': {'collision': None, 'pause': None, 'path_optimal': None},
                   'dynamic_obstacle_count': None, 'static_obstacle_count': None}
        result = workflow.complete(sid, {
            'expected_version': 0, 'report_revision': report['report_revision'],
            'reviewer': 'isolated-fixture-reviewer', 'confirm': True,
            'document': {'status': 'draft', 'tag_schema_version': 1, 'segments': [segment]},
        }, reference)
        self.assertTrue(result['qc_completed'])
        self.assertEqual(result['workflow']['status'], 'queued')
        job = workflow.claim('production-schema-integration-worker')
        for key in ('min_duration_s', 'min_path_length_m', 'objectnav_min_path_length_m'):
            self.assertEqual(job['payload']['config'][key], 0)
        self.assertEqual(job['payload']['config']['sync_tolerance_ms'], 60)
        self.assertTrue(run_job(workflow, job))
        ready = json.loads((workflow.output_root / 'ready.json').read_text(encoding='utf-8'))
        dataset = Path(ready['recordings'][0]['datasets'][0]['path'])
        self.assertEqual(dataset.parent, workflow.output_root / 'PointNav' / '20261007')
        checked = validate_export(dataset)
        self.assertTrue(checked['training_ready'])
        table = pq.read_table(dataset / 'data/chunk-000/episode_000000.parquet')
        self.assertGreater(table.num_rows, 0)
        self.assertTrue(all(len(state) == 9 for state in table['observation.state'].to_pylist()))
        saved = self.qc.document(sid, reference)['document']['segments'][0]
        self.assertEqual(saved['quality'], 'pending')
        self.assertIsNone(saved['review']['collision'])
        self.assertEqual(before, hashlib.sha256((session / 'raw/bag/fixture.mcap').read_bytes()).hexdigest())


if __name__ == '__main__':
    unittest.main()
