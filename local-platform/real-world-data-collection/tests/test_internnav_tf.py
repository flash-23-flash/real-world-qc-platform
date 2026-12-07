import math
import unittest

import numpy as np

from internnav_tf import TemporalTFGraph


def tf(parent, child, xyz=(0, 0, 0), q=(0, 0, 0, 1), stamp=None):
    value = {"header": {"frame_id": parent}, "child_frame_id": child,
             "transform": {"translation": dict(zip("xyz", xyz)),
                           "rotation": dict(zip(("x", "y", "z", "w"), q))}}
    if stamp is not None:
        value["header"]["stamp"] = {"sec": stamp // 1_000_000_000, "nanosec": stamp % 1_000_000_000}
    return value


def msg(*values):
    return {"transforms": list(values)}


class TemporalTFTest(unittest.TestCase):
    def test_static_and_inverse(self):
        g = TemporalTFGraph().add_static(msg(tf("base", "cam", (1, 2, 3)))).finalize()
        np.testing.assert_allclose(g.resolve("base", "cam")[:3, 3], [1, 2, 3])
        np.testing.assert_allclose(g.resolve("cam", "base")[:3, 3], [-1, -2, -3])
        self.assertFalse(g.chain_metadata("base", "cam")["dynamic"])

    def test_dynamic_translation_and_shortest_slerp(self):
        g = TemporalTFGraph(max_gap_ns=100)
        g.add_dynamic(msg(tf("base", "head", (0, 0, 0), (0, 0, 0, 1), 1)), 1)
        g.add_dynamic(msg(tf("base", "head", (2, 0, 0), (0, 0, 1, 0), 101)), 101)
        value = g.resolve("base", "head", 51, tolerance_ns=10)
        np.testing.assert_allclose(value[:3, 3], [1, 0, 0])
        np.testing.assert_allclose(value[:3, :3] @ [1, 0, 0], [0, 1, 0], atol=1e-6)
        meta = g.chain_metadata("base", "head")
        self.assertTrue(meta["dynamic"])
        self.assertEqual(meta["max_timing_delta_ns"], 50)

    def test_dynamic_gap_and_extrapolation_rejected(self):
        g = TemporalTFGraph(max_gap_ns=100)
        g.add_dynamic(msg(tf("base", "head", stamp=1)), 1)
        g.add_dynamic(msg(tf("base", "head", stamp=200)), 200)
        with self.assertRaisesRegex(ValueError, "no unambiguous"):
            g.resolve("base", "head", 100)
        with self.assertRaisesRegex(ValueError, "no unambiguous"):
            g.resolve("base", "head", 301, tolerance_ns=100)

    def test_multiple_parent_and_cycle_are_not_guessed(self):
        g = TemporalTFGraph().add_static(msg(tf("a", "x"), tf("b", "x")))
        with self.assertRaisesRegex(ValueError, "no unambiguous"):
            g.resolve("a", "x")
        cyc = TemporalTFGraph().add_static(msg(tf("a", "b"), tf("b", "c"), tf("c", "a")))
        with self.assertRaisesRegex(ValueError, "multiple TF paths|no unambiguous"):
            cyc.resolve("a", "c")

    def test_ex001_verified_head_policy_prefers_calibrated_edges(self):
        g = TemporalTFGraph(ex001_head_policy=True)
        link_depth = tf("camera_head_front_link", "camera_head_front_depth_frame", (.01258, .02, .0123))
        stale_zero = tf("camera_head_front_link", "camera_head_front_depth_frame", (0, 0, 0))
        measured = tf("camera_head_front_depth_frame", "camera_head_front_color_frame", (.0017259297370910644, -.012215917587280273, .00018224330246448516))
        urdf = tf("camera_head_front_link", "camera_head_front_color_frame", (.01448, .00767, .0123))
        optical = tf("camera_head_front_color_frame", "camera_head_front_color_optical_frame", q=(-.5, .5, -.5, .5))
        # Deliberately put the competing URDF edge first; batch ordering must
        # not alter the explicit calibration policy.
        g.add_static(msg(urdf, optical, link_depth, stale_zero, measured)).finalize()
        result = g.resolve("camera_head_front_link", "camera_head_front_color_optical_frame")
        np.testing.assert_allclose(result[:3, 3], np.array([.01258, .02, .0123]) + np.array([.0017259297370910644, -.012215917587280273, .00018224330246448516]), atol=1e-7)
        reasons = [x["reason"] for x in g.chain_metadata("camera_head_front_link", "camera_head_front_color_optical_frame").get("decisions", [])]
        self.assertTrue(g.chain_metadata("camera_head_front_link", "camera_head_front_color_optical_frame")["path"])


class TemporalTFCacheTests(unittest.TestCase):
    def graph(self):
        return TemporalTFGraph(max_gap_ns=100).add_dynamic(msg(
            tf('base', 'head', (2, 0, 0), (0, 0, 1, 0), stamp=101),
            tf('base', 'head', (0, 0, 0), stamp=1)))

    def test_direct_pre_finalize_lookup_sorts_defensively(self):
        graph = self.graph()
        matrix, delta = graph._dynamic_at(('base', 'head'), 51, 10)
        np.testing.assert_allclose(matrix[:3, 3], [1, 0, 0])
        np.testing.assert_allclose(matrix[:3, :3] @ [1, 0, 0], [0, 1, 0], atol=1e-7)
        self.assertEqual(delta, 50)
        self.assertFalse(graph._finalized)
        self.assertEqual([item[0] for item in graph._dynamic[('base', 'head')]], [101, 1])

    def test_append_invalidates_and_rebuilds_cached_times(self):
        graph = self.graph().finalize()
        old_times = graph._dynamic_times[('base', 'head')]
        graph.add_dynamic(msg(tf('base', 'head', (1.4, 0, 0), stamp=51)))
        self.assertFalse(graph._finalized)
        np.testing.assert_allclose(graph._dynamic_at(('base', 'head'), 51, 10)[0][:3, 3], [1.4, 0, 0])
        np.testing.assert_allclose(graph.resolve('base', 'head', 51)[:3, 3], [1.4, 0, 0])
        self.assertTrue(graph._finalized)
        self.assertIsNot(old_times, graph._dynamic_times[('base', 'head')])
        self.assertEqual(list(graph._dynamic_times[('base', 'head')]), [1, 51, 101])

    def test_finalized_queries_reuse_sort_and_timestamp_cache(self):
        class IndexedOnlyList(list):
            def __iter__(self):
                raise AssertionError('finalized dynamic samples must not be re-sorted or scanned')

        graph = self.graph().finalize()
        key = ('base', 'head')
        times = graph._dynamic_times[key]
        graph._dynamic[key] = IndexedOnlyList(graph._dynamic[key])
        for timestamp in (1, 26, 51, 76, 101, 51):
            matrix, _ = graph._dynamic_at(key, timestamp, 10)
            np.testing.assert_allclose(matrix[0, 3], (timestamp - 1) / 50)
            self.assertIs(graph._dynamic_times[key], times)

    def test_cached_and_defensive_queries_have_identical_results_and_errors(self):
        graph = self.graph()
        key = ('base', 'head')
        timestamps = (-9, 1, 26, 51, 76, 101, 111)
        before = {stamp: graph._dynamic_at(key, stamp, 10) for stamp in timestamps}
        graph.finalize()
        for stamp, (expected, expected_delta) in before.items():
            actual, delta = graph._dynamic_at(key, stamp, 10)
            np.testing.assert_array_equal(actual, expected)
            self.assertEqual(delta, expected_delta)
        for stamp, message in ((-10, 'precedes'), (112, 'exceeds')):
            with self.assertRaisesRegex(ValueError, message):
                graph._dynamic_at(key, stamp, 10)
        graph.max_gap_ns = 99
        with self.assertRaisesRegex(ValueError, 'dynamic TF gap exceeds tolerance'):
            graph._dynamic_at(key, 51, 10)


if __name__ == "__main__":
    unittest.main()
