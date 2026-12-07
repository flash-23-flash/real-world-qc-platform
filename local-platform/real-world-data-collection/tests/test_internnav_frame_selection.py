"""Regressions for approved-window sensor transport and strict dynamic TF gaps."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pyarrow.parquet as pq
from mcap_ros2.writer import Writer

import mcap_to_internnav as adapter
from internnav_tf import TemporalTFGraph
from test_internnav_tf import tf, msg
import test_mcap_to_internnav as fixtures
from test_mcap_to_internnav import make_session, ORIGIN, HEAD_NAME, TF


def image_message(topic, header_ns, log_ns):
    stamp = SimpleNamespace(sec=header_ns // adapter.NS, nanosec=header_ns % adapter.NS)
    decoded = SimpleNamespace(header=SimpleNamespace(stamp=stamp, frame_id='camera'), data=b'jpeg', format='jpeg')
    return topic, 'sensor_msgs/msg/CompressedImage', SimpleNamespace(log_time=log_ns), decoded


class BoundaryCandidateTests(unittest.TestCase):
    def test_context_candidates_survive_but_outside_anchors_never_replace_inside(self):
        start, end, period = 10 * adapter.NS, 11 * adapter.NS, 200_000_000
        anchor, other = '/head/image', '/chassis/image'
        rows = [image_message(anchor, start, start - 1),
                image_message(anchor, start + 1, start - 2),
                image_message(anchor, start + 10_000_000, start + 10_000_000),
                image_message(anchor, end - 10_000_000, end - 10_000_000),
                image_message(anchor, end, end + 1),
                image_message(other, start + 5_000_000, start - 20_000_000),
                image_message(other, end - 5_000_000, end + 190_000_000)]
        with patch.object(adapter, 'messages', return_value=iter(rows)) as read:
            bins = adapter.collect_images([], [anchor, other], start, end, period, anchor_topic=anchor)
        read.assert_called_once_with([], [anchor, other], start - adapter.NS, end + adapter.NS)
        anchors = [group[0][1] for _, group in sorted(bins[anchor].items())]
        self.assertEqual([x['log_time'] for x in anchors], [start + 10_000_000, end - 10_000_000])
        candidates = sorted((item for group in bins[other].values() for _, item in group), key=lambda x: x['timestamp'])
        indexed = [x['timestamp'] for x in candidates], candidates
        self.assertEqual(len(candidates), 2)
        for frame in anchors:
            self.assertIsNotNone(adapter.nearest(indexed, frame['timestamp'], 60_000_000))
        self.assertIsNone(adapter.nearest(indexed, start + 100_000_000, 60_000_000))

    def test_default_caller_still_clips_all_topics(self):
        timestamp = 10 * adapter.NS
        rows = [image_message('/rgb', timestamp, timestamp - 1)]
        with patch.object(adapter, 'messages', return_value=iter(rows)):
            bins = adapter.collect_images([], ['/rgb'], timestamp, timestamp + adapter.NS, 200_000_000)
        self.assertFalse(bins)


class RecordedTopologyTests(unittest.TestCase):
    def test_reverse_static_edge_retains_dynamic_camera_during_first_gap(self):
        graph = TemporalTFGraph().add_static(msg(tf('root', 'base', (1, 0, 0))))
        graph.add_dynamic(msg(tf('root', 'head', stamp=1),
                              tf('root', 'head', stamp=100_000_001)))
        with self.assertRaisesRegex(ValueError, 'no unambiguous'):
            graph.resolve('base', 'head', 50_000_001, 60_000_000)
        self.assertTrue(adapter._recorded_dynamic_chain(graph, 'base', 'head'))
        self.assertTrue(adapter._recorded_dynamic_chain(graph, 'head', 'base'))
        self.assertTrue(adapter._recorded_dynamic_chain(graph, ' /base ', '/head'))
        issues = adapter._dynamic_tf_diagnostics(graph, 'base', 'head', 50_000_001, 60_000_000)
        self.assertEqual(issues[0]['message'], 'dynamic TF gap exceeds tolerance')
        self.assertEqual(issues[0]['neighbor_delta_ms'], [-50.0, 50.0])
        np.testing.assert_allclose(graph.resolve('base', 'head', 100_000_001)[:3, 3], [-1, 0, 0])

    def test_ambiguous_or_conflicted_topology_is_not_auxiliary(self):
        cycle = TemporalTFGraph().add_static(msg(tf('a', 'b'), tf('b', 'c')))
        cycle.add_dynamic(msg(tf('c', 'a', stamp=1)))
        with self.assertRaisesRegex(ValueError, 'multiple recorded TF paths'):
            adapter._recorded_dynamic_chain(cycle, 'a', 'c')
        conflict = TemporalTFGraph().add_dynamic(msg(tf('base', 'head', stamp=1),
                                                     tf('other', 'head', stamp=1)))
        with self.assertRaisesRegex(ValueError, 'conflicted recorded TF path'):
            adapter._recorded_dynamic_chain(conflict, 'base', 'head')
        self.assertFalse(adapter._recorded_dynamic_chain(conflict, 'base', 'absent'))


class DynamicFrameSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def add_dynamic_head(self, session, *, missing=lambda _t: False, duration=4.0):
        with Writer(str(session / 'raw/bag/dynamic.mcap')) as writer:
            schema = writer.register_msgdef('tf2_msgs/msg/TFMessage', TF)
            for index in range(-2, round(duration / .02) + 3):
                seconds = index * .02
                if missing(seconds):
                    continue
                timestamp = ORIGIN + round(seconds * adapter.NS)
                writer.write_message('/tf', schema,
                    msg(tf('base_link', HEAD_NAME, (0.1 + seconds * .01, 0, 1.2), stamp=timestamp)),
                    log_time=timestamp)

    def convert(self, session, **kwargs):
        return fixtures.McapToInternNavTest.convert(self, session, **kwargs)

    def test_sparse_real_tf_gap_drops_one_frame_and_caches_extrinsics(self):
        session, _ = make_session(self.root, head=True, duration=4.0)
        self.add_dynamic_head(session, missing=lambda t: 1.97 <= t <= 2.03)
        original = TemporalTFGraph.resolve
        accepted_calls = {}

        def tracked(graph, base, target, timestamp_ns=None, tolerance_ns=None):
            result = original(graph, base, target, timestamp_ns, tolerance_ns)
            if base == 'base_link' and target == HEAD_NAME and timestamp_ns is not None:
                accepted_calls[timestamp_ns] = accepted_calls.get(timestamp_ns, 0) + 1
            return result

        with patch.object(TemporalTFGraph, 'resolve', tracked):
            output, report, table = self.convert(session)
        quality = report['quality']
        self.assertEqual((quality['anchor_frames'], quality['synchronized_frames'], quality['usable_frames']), (21, 21, 20))
        self.assertEqual(quality['sync_ratio'], 1.0)
        self.assertAlmostEqual(quality['usable_ratio'], 20 / 21)
        self.assertEqual(quality['dropped_by_reason'], {'dynamic_tf': 1})
        dropped = quality['dropped_frame_details'][0]
        self.assertEqual(dropped['timestamp_ns'], ORIGIN + 2 * adapter.NS)
        self.assertEqual(dropped['reasons'][0]['camera'], HEAD_NAME)
        self.assertIn('no unambiguous TF path', dropped['reasons'][0]['message'])
        issue = dropped['reasons'][0]['timing_issues'][0]
        self.assertEqual(issue['message'], 'dynamic TF gap exceeds tolerance')
        self.assertEqual(issue['max_gap_ms'], 60.0)
        self.assertEqual(issue['neighbor_delta_ms'], [-40.0, 40.0])
        sidecar = pq.read_table(output / 'meta/camera_poses.parquet').to_pylist()
        head_rows = [row for row in sidecar if row['camera'] == HEAD_NAME]
        self.assertEqual(len(head_rows), 20)
        self.assertNotIn(ORIGIN + 2 * adapter.NS, [row['timestamp_ns'] for row in head_rows])
        self.assertTrue(all(np.isfinite(row['pose.' + HEAD_NAME]).all() for row in table.to_pylist()))
        # First anchor is also resolved once for camera setup. All later
        # retained poses are resolved once during selection, never on export.
        for timestamp, count in accepted_calls.items():
            self.assertEqual(count, 2 if timestamp == ORIGIN else 1)

    def test_first_anchor_tf_gap_is_not_downgraded_to_null_camera(self):
        session, _ = make_session(self.root, head=True, duration=4.0)
        self.add_dynamic_head(session, missing=lambda t: -.03 <= t <= .03)
        output, report, table = self.convert(session)
        self.assertEqual(report['quality']['dropped_by_reason'], {'dynamic_tf': 1})
        self.assertEqual(report['quality']['usable_frames'], 20)
        cameras = json.loads((output / 'meta/camera_config.json').read_text())['cameras']
        head = next(row for row in cameras if row['name'] == HEAD_NAME)
        self.assertTrue(head['pose_available'])
        self.assertEqual(head['pose_mode'], 'dynamic_tf')
        self.assertIsNone(head['calibration_error'])
        self.assertTrue(all(np.isfinite(row['pose.' + HEAD_NAME]).all() for row in table.to_pylist()))

    def test_large_actual_tf_gap_still_rejects_whole_export(self):
        session, _ = make_session(self.root, head=True, duration=4.0)
        self.add_dynamic_head(session, missing=lambda t: 1.76 <= t <= 2.24)
        with self.assertRaisesRegex(ValueError, 'duration/path/synchronization gates') as raised:
            self.convert(session)
        quality = json.loads(str(raised.exception).split('gates: ', 1)[1])
        self.assertEqual(quality['sync_ratio'], 1.0)
        self.assertLess(quality['usable_ratio'], .95)
        self.assertGreaterEqual(quality['dropped_by_reason']['dynamic_tf'], 3)
        self.assertFalse((self.root / 'output/data/chunk-000/episode_000000.parquet').exists())

    def test_at_least_two_usable_frames_still_required(self):
        session, _ = make_session(self.root, head=True, duration=.2)
        self.add_dynamic_head(session, missing=lambda t: -.03 <= t <= .03, duration=.2)
        with self.assertRaisesRegex(ValueError, 'fewer than two synchronized frames'):
            self.convert(session)


if __name__ == '__main__':
    unittest.main()
