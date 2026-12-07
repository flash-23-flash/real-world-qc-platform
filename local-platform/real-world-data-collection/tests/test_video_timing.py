#!/usr/bin/env python3
"""Pure timestamp inference and fake-writer tests; no ROS or OpenCV required."""
from __future__ import annotations

import copy
import math
from pathlib import Path
import tempfile
import unittest

from derive_session import write_video
from video_timing import infer_video_timing


def frame_rows(header_stamps, bag_stamps=None):
    if bag_stamps is None:
        bag_stamps = [10_000_000_000 + i * 20_000_000 for i in range(len(header_stamps))]
    return [
        {
            "timestamp_ns": header,
            "bag_timestamp_ns": bag,
            "stream": "head_compressed",
            "frame_index": index,
        }
        for index, (header, bag) in enumerate(zip(header_stamps, bag_stamps))
    ]


class InferVideoTimingTests(unittest.TestCase):
    def assert_contract(self, result, count):
        self.assertEqual(result["frame_count"], count)
        self.assertIsInstance(result["frame_count"], int)
        self.assertIsInstance(result["fps"], float)
        self.assertTrue(math.isfinite(result["fps"]))
        self.assertGreater(result["fps"], 0)
        self.assertIsInstance(result["duration_s"], float)
        self.assertAlmostEqual(result["duration_s"], count / result["fps"])
        self.assertEqual(result["timing_mode"], "constant_frame_rate")
        self.assertIsInstance(result["warnings"], list)
        self.assertTrue(all(isinstance(warning, str) and warning.strip()
                            for warning in result["warnings"]))
        self.assertIsInstance(result["note"], str)
        note = result["note"].lower()
        self.assertRegex(note, r"cfr|constant[- ]frame[- ]rate")
        self.assertRegex(note, r"approximat|average")
        self.assertRegex(note, r"vfr|variable[- ]frame[- ]rate")

    def test_prefers_header_timestamps_when_both_sources_are_valid(self):
        rows = frame_rows([1_000_000_000, 1_040_000_000, 1_080_000_000])
        result = infer_video_timing(rows)
        self.assert_contract(result, 3)
        self.assertEqual(result["timing_source"], "timestamp_ns")
        self.assertAlmostEqual(result["fps"], 25.0)
        self.assertAlmostEqual(result["timestamp_span_s"], 0.08)
        self.assertAlmostEqual(result["duration_s"], 0.12)
        self.assertEqual(result["warnings"], [])

    def test_recorded_608_frame_span_produces_measured_rate(self):
        count = 608
        span_ns = 20_432_358_144
        # A large epoch catches precision loss from converting each timestamp
        # to float before subtracting the first timestamp.
        origin_ns = 1_756_000_000_000_000_000
        stamps = [origin_ns + index * span_ns // (count - 1) for index in range(count)]
        result = infer_video_timing(frame_rows(stamps))
        self.assert_contract(result, count)
        self.assertEqual(result["timing_source"], "timestamp_ns")
        self.assertAlmostEqual(result["fps"], 29.7077799695, places=9)
        self.assertAlmostEqual(result["timestamp_span_s"], 20.432358144, places=9)
        self.assertAlmostEqual(result["duration_s"], count / result["fps"], places=9)
        self.assertGreater(result["duration_s"], result["timestamp_span_s"])

    def test_irregular_timestamps_use_average_cfr_rate_without_dropping_frames(self):
        result = infer_video_timing(frame_rows([
            1_000_000_000, 1_100_000_000, 1_600_000_000, 2_000_000_000,
        ]))
        self.assert_contract(result, 4)
        self.assertEqual(result["timing_source"], "timestamp_ns")
        self.assertEqual(result["fps"], 3.0)
        self.assertEqual(result["timestamp_span_s"], 1.0)
        self.assertAlmostEqual(result["duration_s"], 4.0 / 3.0)

    def test_two_frames_and_slow_capture_are_valid(self):
        result = infer_video_timing(frame_rows([1_000_000_000, 3_000_000_000]))
        self.assert_contract(result, 2)
        self.assertEqual(result["fps"], 0.5)
        self.assertEqual(result["timestamp_span_s"], 2.0)
        self.assertEqual(result["duration_s"], 4.0)

    def test_invalid_header_values_select_bag_timestamps_and_warn(self):
        for invalid in (None, 0, -1, True, False, 1_040_000_000.0, "1040000000"):
            with self.subTest(invalid=invalid):
                rows = frame_rows([1_000_000_000, invalid, 1_080_000_000])
                result = infer_video_timing(rows)
                self.assert_contract(result, 3)
                self.assertEqual(result["timing_source"], "bag_timestamp_ns")
                self.assertEqual(result["fps"], 50.0)
                self.assertEqual(result["timestamp_span_s"], 0.04)
                self.assertTrue(result["warnings"])

    def test_missing_header_or_nonmonotonic_header_uses_bag(self):
        cases = [
            frame_rows([1_000_000_000, 1_000_000_000, 1_080_000_000]),
            frame_rows([1_000_000_000, 900_000_000, 1_080_000_000]),
            frame_rows([1_080_000_000, 1_040_000_000, 1_000_000_000]),
        ]
        missing_header = frame_rows([1_000_000_000, 1_040_000_000, 1_080_000_000])
        del missing_header[1]["timestamp_ns"]
        cases.append(missing_header)
        for rows in cases:
            with self.subTest(rows=rows):
                result = infer_video_timing(rows)
                self.assert_contract(result, len(rows))
                self.assertEqual(result["timing_source"], "bag_timestamp_ns")
                self.assertEqual(result["fps"], 50.0)
                self.assertTrue(result["warnings"])

    def test_invalid_bag_does_not_override_valid_header(self):
        result = infer_video_timing(frame_rows(
            [1_000_000_000, 1_040_000_000, 1_080_000_000], [None, 0, True],
        ))
        self.assert_contract(result, 3)
        self.assertEqual(result["timing_source"], "timestamp_ns")
        self.assertEqual(result["fps"], 25.0)

    def test_both_invalid_sources_use_explicit_fallback_and_keep_all_frames(self):
        for bad_bag in (
            [None, None, None], [0, 10, 20], [1, 1, 2], [3, 2, 1],
            [1, True, 3], [1, 2.0, 3], ["1", "2", "3"],
        ):
            with self.subTest(bag=bad_bag):
                result = infer_video_timing(frame_rows([0, 0, 0], bad_bag), fallback_fps=24.0)
                self.assert_contract(result, 3)
                self.assertEqual(result["timing_source"], "fallback")
                self.assertEqual(result["fps"], 24.0)
                self.assertIsNone(result["timestamp_span_s"])
                self.assertEqual(result["duration_s"], 0.125)
                self.assertTrue(result["warnings"])

    def test_missing_bag_timestamp_with_unusable_header_falls_back(self):
        rows = frame_rows([0, 0, 0])
        del rows[1]["bag_timestamp_ns"]
        result = infer_video_timing(rows)
        self.assert_contract(result, 3)
        self.assertEqual(result["timing_source"], "fallback")
        self.assertEqual(result["fps"], 15.0)
        self.assertIsNone(result["timestamp_span_s"])
        self.assertTrue(result["warnings"])

    def test_empty_rows_have_zero_duration_and_explicit_fallback_warning(self):
        result = infer_video_timing([])
        self.assert_contract(result, 0)
        self.assertEqual(result["fps"], 15.0)
        self.assertEqual(result["duration_s"], 0.0)
        self.assertEqual(result["timing_source"], "fallback")
        self.assertIsNone(result["timestamp_span_s"])
        self.assertTrue(result["warnings"])

    def test_single_frame_cannot_infer_rate(self):
        result = infer_video_timing(frame_rows([1_000_000_000]), fallback_fps=20.0)
        self.assert_contract(result, 1)
        self.assertEqual(result["fps"], 20.0)
        self.assertEqual(result["duration_s"], 0.05)
        self.assertEqual(result["timing_source"], "fallback")
        self.assertIsNone(result["timestamp_span_s"])
        self.assertTrue(result["warnings"])

    def test_invalid_fallback_fps_rejected_even_with_valid_source(self):
        valid_rows = frame_rows([1_000_000_000, 1_040_000_000])
        for fps in (0.0, -1.0, math.nan, math.inf, -math.inf):
            for rows in ([], valid_rows):
                with self.subTest(fps=fps, frames=len(rows)):
                    with self.assertRaises(ValueError):
                        infer_video_timing(rows, fallback_fps=fps)

    def test_input_records_are_not_changed(self):
        rows = frame_rows([1_000_000_000, 1_040_000_000, 1_080_000_000])
        before = copy.deepcopy(rows)
        infer_video_timing(rows)
        self.assertEqual(rows, before)


class FakeFrame:
    def __init__(self, width=640, height=480):
        self.shape = (height, width, 3)


class FakeWriter:
    def __init__(self, opened=True, fail_write=False):
        self.opened = opened
        self.fail_write = fail_write
        self.frames = []
        self.release_count = 0

    def isOpened(self):
        return self.opened

    def write(self, frame):
        if self.fail_write:
            raise RuntimeError("simulated encoder write failure")
        self.frames.append(frame)

    def release(self):
        self.release_count += 1


class FakeCV2:
    def __init__(self, writer=None, fail_resize=False):
        self.writer = writer if writer is not None else FakeWriter()
        self.fail_resize = fail_resize
        self.writer_calls = []
        self.resize_calls = []

    def VideoWriter_fourcc(self, *letters):
        return "".join(letters)

    def VideoWriter(self, output, fourcc, fps, size):
        self.writer_calls.append((output, fourcc, fps, size))
        return self.writer

    def resize(self, frame, size):
        self.resize_calls.append((frame, size))
        if self.fail_resize:
            raise RuntimeError("simulated resize failure")
        return FakeFrame(*size)


class WriteVideoTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="vln-video-timing-test-")
        self.addCleanup(self.temporary.cleanup)
        self.output = Path(self.temporary.name) / "derived" / "head_rgb.mp4"

    def test_measured_fps_reaches_writer_without_rounding(self):
        cv2 = FakeCV2()
        frames = [FakeFrame(), FakeFrame()]
        fps = 29.7077799695
        self.assertEqual(write_video(cv2, frames, self.output, fps=fps), 2)
        self.assertEqual(cv2.writer_calls, [(str(self.output), "mp4v", fps, (640, 480))])
        self.assertEqual(cv2.writer.frames, frames)
        self.assertEqual(cv2.writer.release_count, 1)
        self.assertTrue(self.output.parent.is_dir())

    def test_fps_argument_is_required(self):
        with self.assertRaises(TypeError):
            write_video(FakeCV2(), [FakeFrame()], self.output)

    def test_nonfinite_or_nonpositive_fps_is_rejected(self):
        for fps in (0.0, -1.0, math.nan, math.inf, -math.inf):
            with self.subTest(fps=fps):
                cv2 = FakeCV2()
                with self.assertRaises(ValueError):
                    write_video(cv2, [FakeFrame()], self.output, fps=fps)
                self.assertEqual(cv2.writer_calls, [])

    def test_empty_frames_do_not_create_writer(self):
        cv2 = FakeCV2()
        self.assertEqual(write_video(cv2, [], self.output, fps=25.0), 0)
        self.assertEqual(cv2.writer_calls, [])

    def test_failed_writer_open_raises_and_releases(self):
        cv2 = FakeCV2(FakeWriter(opened=False))
        with self.assertRaises(RuntimeError):
            write_video(cv2, [FakeFrame()], self.output, fps=25.0)
        self.assertEqual(cv2.writer.frames, [])
        self.assertEqual(cv2.writer.release_count, 1)

    def test_write_failure_releases_writer(self):
        cv2 = FakeCV2(FakeWriter(fail_write=True))
        with self.assertRaisesRegex(RuntimeError, "simulated encoder write failure"):
            write_video(cv2, [FakeFrame()], self.output, fps=25.0)
        self.assertEqual(cv2.writer.release_count, 1)

    def test_mismatched_frame_dimensions_are_resized(self):
        first, second = FakeFrame(), FakeFrame(320, 240)
        cv2 = FakeCV2()
        self.assertEqual(write_video(cv2, [first, second], self.output, fps=25.0), 2)
        self.assertEqual(cv2.resize_calls, [(second, (640, 480))])
        self.assertIs(cv2.writer.frames[0], first)
        self.assertEqual(cv2.writer.frames[1].shape, first.shape)
        self.assertEqual(cv2.writer.release_count, 1)

    def test_resize_failure_releases_writer(self):
        cv2 = FakeCV2(fail_resize=True)
        with self.assertRaisesRegex(RuntimeError, "simulated resize failure"):
            write_video(cv2, [FakeFrame(), FakeFrame(320, 240)], self.output, fps=25.0)
        self.assertEqual(cv2.writer.release_count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
