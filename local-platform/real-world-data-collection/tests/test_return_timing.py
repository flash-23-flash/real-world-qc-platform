"""Unit tests for durable return timing metadata (no ROS/MinIO/filesystem)."""
from __future__ import annotations

import unittest

from return_timing import ReturnTiming


class Clock:
    def __init__(self):
        self.wall_value = 1_700_000_000.0
        self.mono_value = 100.0

    def wall(self):
        return self.wall_value

    def mono(self):
        return self.mono_value

    def advance(self, seconds):
        self.wall_value += seconds
        self.mono_value += seconds


class ReturnTimingTest(unittest.TestCase):
    def make(self):
        clock = Clock()
        return clock, ReturnTiming(wall_clock=clock.wall, monotonic_clock=clock.mono)

    def test_stage_transition_is_not_throttled(self):
        clock, timing = self.make()
        self.assertTrue(timing.transition("hashing"))
        # A transition must be visible even when it happens immediately after
        # another transition; the caller's 1-second status throttle is separate.
        self.assertTrue(timing.transition("uploading"))
        snapshot = timing.snapshot()
        self.assertEqual(snapshot["stage"], "uploading")
        self.assertIn("hashing", snapshot["stages"])
        self.assertEqual(snapshot["stages"]["hashing"]["entries"], 1)
        self.assertEqual(snapshot["stages"]["uploading"]["entries"], 1)

    def test_processing_time_accumulates_across_restart_without_idle_gap(self):
        clock, first = self.make()
        first.transition("hashing")
        clock.advance(3)
        previous = {"timing": first.snapshot()}
        # A new process starts later; the downtime is not added to processing.
        clock.advance(100)
        second = ReturnTiming(previous, historical=True, wall_clock=clock.wall, monotonic_clock=clock.mono)
        second.transition("uploading")
        clock.advance(2)
        snapshot = second.snapshot()
        self.assertAlmostEqual(snapshot["processing_elapsed_s"], 5.0, places=4)
        self.assertTrue(snapshot["history_incomplete"])

    def test_awaiting_cpfs_is_not_pipeline_finished(self):
        clock, timing = self.make()
        timing.transition("awaiting_cpfs")
        clock.advance(8)
        snapshot = timing.snapshot()
        self.assertNotIn("pipeline_finished_observed_at", snapshot)
        self.assertNotIn("stop_to_cleaned_observed_s", snapshot)

    def test_remote_receipt_time_is_separate_from_observed_time(self):
        clock, timing = self.make()
        timing.recording_ended("2023-11-14T22:13:20+00:00")
        timing.transition("uploading")
        clock.advance(4)
        timing.mark("minio_commit_completed_at")
        timing.mark("minio_complete_observed_at")
        timing.cpfs_receipt_verified("2023-11-14T22:13:40+00:00")
        observed = timing.data["milestones"]["cpfs_receipt_verified_observed_at"]
        self.assertNotEqual(observed, "2023-11-14T22:13:40+00:00")
        self.assertEqual(timing.data["cpfs_verified_time_source"], "signed_cpfs_receipt; remote clock")
        timing.mark("cleaned_observed_at")
        snapshot = timing.snapshot()
        self.assertEqual(snapshot["stop_to_cpfs_verified_s"], 20.0)
        self.assertIn("stop_to_cpfs_observed_s", snapshot)

    def test_old_status_does_not_get_fabricated_times(self):
        clock = Clock()
        timing = ReturnTiming({"state": "awaiting_cpfs", "updated_at": "old"},
                              historical=True, wall_clock=clock.wall, monotonic_clock=clock.mono)
        snapshot = timing.snapshot()
        self.assertTrue(snapshot["history_incomplete"])
        self.assertNotIn("pipeline_finished_observed_at", snapshot)
        self.assertNotIn("recording_ended_at", snapshot)


if __name__ == "__main__":
    unittest.main()
