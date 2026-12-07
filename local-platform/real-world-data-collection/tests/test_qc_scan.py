import tempfile
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from test_timeline_index import make_fixture
from timeline_index import build_index
from qc_scan import scan_session
import qc_scan


class QCScanTests(unittest.TestCase):
    def test_closed_bag_and_samples_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = make_fixture(root)
            cache = root / ".cache"
            build_index(session, cache, lambda _: None)
            report = scan_session(session, cache, "sampled")
            self.assertEqual(report["schema_version"], "vln-qc-report/1")
            self.assertTrue(any(x["name"] == "mcap_boundary" and x["status"] == "pass" for x in report["checks"]))
            self.assertTrue(report["topic_stats"])
            self.assertEqual(report["raw_read_only"], True)
            self.assertEqual(report["source_episode_sha256"], hashlib.sha256((session / "episode.json").read_bytes()).hexdigest())
            self.assertTrue(any(x["name"] == "source_metadata_stable" and x["status"] == "pass" for x in report["checks"]))

    def test_changed_episode_metadata_during_scan_cannot_produce_approvable_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = make_fixture(Path(tmp))
            original = (session / "episode.json").read_bytes()
            original_summary = qc_scan._summary
            def mutate(files):
                metadata = json.loads(original)
                metadata["instruction"] = "changed during the scan"
                (session / "episode.json").write_text(json.dumps(metadata), encoding="utf-8")
                return original_summary(files)
            with patch("qc_scan._summary", side_effect=mutate):
                report = scan_session(session, None, "full")
            self.assertEqual(report["overall_status"], "fail")
            self.assertEqual(report["source_episode_sha256"], hashlib.sha256(original).hexdigest())
            self.assertTrue(any(x["name"] == "source_metadata_stable" and x["status"] == "fail" for x in report["checks"]))

    def test_missing_required_topic_is_a_failing_check_not_only_a_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = make_fixture(Path(tmp))
            report = scan_session(session, None, "full", {"required_topics": ["/missing_required_camera"]})
            required = next(row for row in report["checks"] if row["name"] == "required_topics")
            self.assertEqual(required["status"], "fail")
            self.assertEqual(required["missing_topics"], ["/missing_required_camera"])
            self.assertEqual(report["overall_status"], "fail")
            default = scan_session(session, None, "full", {"required_topics": []})
            self.assertFalse(any(row["name"] == "required_topics" for row in default["checks"]))


if __name__ == "__main__":
    unittest.main()
