"""Recording-date filtering uses original timestamps, not export batch names."""
from pathlib import Path
import tempfile
import unittest

from qc_store import QCStore
from qc_workflow import QCWorkflow, recording_date_fields, recording_title_prefix


class RecordingDateTest(unittest.TestCase):
    def test_original_offset_timestamp_converted_to_china_time(self):
        result = recording_date_fields({"id": "7F_20261004_235900_hash",
                                        "started_at": "2026-10-04T16:01:02Z",
                                        "title": "20261007_ObjectNav_task", "batch_date": "20261007"})
        self.assertEqual(result["recorded_date"], "2026-10-05")
        self.assertEqual(result["recorded_at"], "2026-10-05T00:01:02+08:00")
        self.assertEqual(result["recorded_date_source"], "started_at")

    def test_boundary_and_non_utc_offset(self):
        for stamp, expected in (("2026-10-04T15:59:59.999999+00:00", "2026-10-04"),
                                ("2026-10-04T16:00:00+00:00", "2026-10-05"),
                                ("2026-10-05T02:00:00+11:00", "2026-10-04"),
                                ("2026-10-05T23:59:59+08:00", "2026-10-05")):
            self.assertEqual(recording_date_fields({"started_at": stamp})["recorded_date"], expected)

    def test_date_only_has_no_fabricated_timestamp(self):
        result = recording_date_fields({"started_at": "2026-10-05"})
        self.assertEqual(result["recorded_date"], "2026-10-05")
        self.assertIsNone(result["recorded_at"])
        self.assertEqual(result["recorded_date_source"], "started_at_date_only")

    def test_title_uses_full_source_time_in_china_timezone(self):
        row = {"id": "2_20261016_211007_hash", "started_at": "2026-10-16T21:10:07Z"}
        self.assertEqual(recording_title_prefix(row), "20261017_051007")

    def test_title_date_fallback_does_not_use_export_batch_date(self):
        row = {"id": "rec_20261004_230001_hash", "started_at": "2026-10-05"}
        self.assertEqual(recording_title_prefix(row), "20261005")
        self.assertEqual(recording_title_prefix({"id": "unknown", "batch_date": "20261007"}), "未知日期")

    def test_missing_invalid_and_timezone_ambiguous_metadata_can_use_id(self):
        for timestamp in (None, "", "bad-time", "2026-10-07T02:00:00"):
            result = recording_date_fields({"id": "7F_20261004_230001_hash", "started_at": timestamp})
            self.assertEqual(result["recorded_date"], "2026-10-04")
            self.assertEqual(result["recorded_date_source"], "session_id")
            self.assertIsNone(result["recorded_at"])

    def test_unknown_does_not_infer_from_display_or_modification_metadata(self):
        result = recording_date_fields({"id": "demo", "title": "20261007_ObjectNav_20261004",
                                        "batch_date": "20261007", "assigned_at": "2026-10-05T00:00:00Z",
                                        "updated_at": "2026-10-05T00:00:00Z", "recorded_date": "2026-10-05"})
        self.assertIsNone(result["recorded_date"])
        self.assertIsNone(result["recorded_at"])
        self.assertEqual(result["recorded_date_source"], "unknown")

    def test_invalid_id_calendar_or_time_not_accepted(self):
        for sid in ("rec_20260230_120000_hash", "rec_20261004_250000_hash", "rec_20261007_hash"):
            self.assertIsNone(recording_date_fields({"id": sid})["recorded_date"])

    def test_board_exposes_source_date_without_mutating_original_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "raw").mkdir()
            (root / "cache").mkdir()
            store = QCStore(root / "qc", root / "raw", root / "cache")
            workflow = QCWorkflow(store, root / "output", export_date="20261007")
            source = {"id": "rec_20261004_230001_hash", "title": "go to table",
                      "started_at": "2026-10-04T16:00:00Z", "duration_s": 10}
            row = workflow.board([source])["assignments"][0]
            self.assertEqual(row["recorded_date"], "2026-10-05")
            self.assertEqual(row["title"], "20261005_000000_待标注_go to table")
            self.assertEqual(row["started_at"], source["started_at"])
            self.assertNotIn("recorded_date", source)


if __name__ == "__main__":
    unittest.main()
