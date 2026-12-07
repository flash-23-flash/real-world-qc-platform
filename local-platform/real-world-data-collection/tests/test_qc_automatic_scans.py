"""Automatic full QC is independent of viewers and never implies approval."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from qc_team_server import AutomaticFullScans, ScanQueue, TeamCatalog, TeamServer
from test_timeline_index import make_fixture
from timeline_index import build_index, cache_path
from timeline_server import Catalog


class AutomaticScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.session = make_fixture(base / "recordings")
        build_index(self.session, base / "cache", lambda _: None)
        self.catalog = TeamCatalog(base / "recordings", base / "cache", Path(__file__).parent / "replay_static",
                                   base / "annotations", base / "qc", output_root=base / "episodes",
                                   converter=Path(__file__).with_name("mcap_to_episode.py"))
        self.queue = self.new_queue()
        self.sid = self.session.name
        self.rows = [{"id": self.sid, "status": "ready"}]

    def new_queue(self):
        queue = ScanQueue(self.catalog)
        self.addCleanup(queue.executor.shutdown, wait=True)
        return queue

    def report(self, status="needs_review"):
        return {"mode": "full", "overall_status": status, "status": status,
                "checks": [], "manual_checks": [], **self.queue.source_identity(self.sid)}

    def test_cold_catalog_uses_metadata_not_replay_engine_or_message_aggregates(self):
        baseline = Catalog.list_sessions(self.catalog)
        self.catalog.catalog_cache = None
        with patch.object(self.catalog, "engine", side_effect=AssertionError("must not cold-load replay engines")), \
                patch.object(self.catalog.sources, "sessions", wraps=self.catalog.sources.sessions) as enumerate_sources:
            light = self.catalog.list_sessions()
        self.assertEqual(enumerate_sources.call_count, 1)
        self.assertEqual(light, baseline)
        self.assertEqual(light["sessions"][0]["status"], "ready")

    def test_lightweight_catalog_rejects_stale_source_index(self):
        import os
        bag = next((self.session / "raw/bag").glob("*.mcap"))
        stamp = bag.stat()
        os.utime(bag, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1000))
        rows = self.catalog.list_sessions()["sessions"]
        self.assertEqual(rows[0]["status"], "error")
        self.assertIn("source identity changed", rows[0]["error"])
        self.assertEqual(self.queue.enqueue_missing_full_scans(rows)["queued"], 0)

    def test_corrupt_index_is_reported_without_breaking_catalog(self):
        index = cache_path(self.catalog.cache, self.session)
        index.write_bytes(b"not a sqlite index")
        rows = self.catalog.list_sessions()["sessions"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "error")
        self.assertIn("DatabaseError", rows[0]["error"])

    def wait_job(self, status="succeeded", queue=None):
        queue = queue or self.queue
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = queue.get(self.sid)
            if job and job["status"] == status:
                return job
            time.sleep(.01)
        self.fail(f"job did not reach {status}: {queue.get(self.sid)}")

    def test_full_reports_including_failures_and_reviewed_passes_are_preserved(self):
        for status in ("pass", "fail", "needs_review", "warning"):
            with self.subTest(status=status):
                report = self.catalog.qc.save_report(self.sid, dict(self.report(status), reviewed_by="Colleague"))
                result = self.queue.enqueue_missing_full_scans(self.rows)
                self.assertEqual(result["queued"], 0)
                self.assertEqual(self.catalog.qc.report(self.sid), report)
                self.assertIsNone(self.queue.get(self.sid))

    def test_source_change_and_sampled_report_each_trigger_one_full_scan(self):
        previous = self.catalog.qc.save_report(self.sid, dict(self.report(), mode="sampled"))
        with patch("qc_team_server.scan_session", side_effect=lambda *args: self.report()) as scan:
            self.assertEqual(self.queue.enqueue_missing_full_scans(self.rows)["queued"], 1)
            self.wait_job()
            self.assertEqual(self.queue.enqueue_missing_full_scans(self.rows)["queued"], 0)
            self.assertEqual(scan.call_count, 1)
            episode = self.session / "episode.json"
            metadata = json.loads(episode.read_text())
            episode.write_text(json.dumps(dict(metadata, instruction="Updated source metadata")))
            self.assertEqual(self.queue.enqueue_missing_full_scans(self.rows)["queued"], 1)
            self.wait_job()
            self.assertEqual(scan.call_count, 2)
            self.assertNotEqual(previous["report_revision"], self.catalog.qc.report(self.sid)["report_revision"])

    def test_auto_job_exposes_safe_report_revision_transition(self):
        previous = self.catalog.qc.save_report(self.sid, dict(self.report(), mode="sampled"))
        release = threading.Event()
        def scanner(*args):
            release.wait(5)
            return self.report()
        with patch("qc_team_server.scan_session", side_effect=scanner):
            try:
                job = self.queue.submit(self.sid, "full", automatic=True)
                self.assertEqual(job["trigger"], "automatic")
                self.assertEqual(job["previous_report_revision"], previous["report_revision"])
                self.assertEqual(job["running_report_revision"], self.catalog.qc.report(self.sid)["report_revision"])
            finally:
                release.set()
            finished = self.wait_job()
        report = self.catalog.qc.report(self.sid)
        self.assertEqual(finished["report_revision"], report["report_revision"])
        self.assertEqual(report["scan_job_id"], job["id"])
        self.assertNotEqual(finished["running_report_revision"], report["report_revision"])
        self.assertNotIn("reviewed_by", report)

    def test_concurrent_auto_and_manual_requests_share_inflight_job(self):
        release = threading.Event()
        def scan(*args):
            release.wait(5)
            return self.report()
        with patch("qc_team_server.scan_session", side_effect=scan) as scanner:
            try:
                with ThreadPoolExecutor(max_workers=8) as pool:
                    jobs = list(pool.map(lambda _: self.queue.submit(self.sid, "full", automatic=True), range(16)))
                manual = self.queue.submit(self.sid, "full")
                self.assertEqual({job["id"] for job in jobs} | {manual["id"]}, {manual["id"]})
                self.assertEqual(scanner.call_count, 1)
            finally:
                release.set()
            self.wait_job()

    def test_not_ready_recording_metadata_and_partial_mcap_are_not_enqueued(self):
        for status in ("not_indexed", "copying", "raw_unavailable", "video_only", "error"):
            self.assertEqual(self.queue.enqueue_missing_full_scans([{"id": self.sid, "status": status}])["queued"], 0)
        episode = self.session / "episode.json"
        metadata = episode.read_text()
        episode.write_text(json.dumps({"recording_status": "recording"}))
        self.assertEqual(len(self.queue.enqueue_missing_full_scans(self.rows)["unavailable"]), 1)
        episode.write_text(metadata)
        bag = next((self.session / "raw/bag").glob("*.mcap"))
        with bag.open("r+b") as stream:
            stream.truncate(bag.stat().st_size - 8)
        self.assertEqual(len(self.queue.enqueue_missing_full_scans(self.rows)["unavailable"]), 1)
        self.assertIsNone(self.queue.get(self.sid))
        self.assertIsNone(self.catalog.qc.report(self.sid))

    def test_one_unavailable_source_does_not_block_healthy_source(self):
        rows = [{"id": "other_robot", "status": "ready"}, *self.rows]
        with patch("qc_team_server.scan_session", return_value=self.report()):
            result = self.queue.enqueue_missing_full_scans(rows)
            self.wait_job()
        self.assertEqual(result["queued"], 1)
        self.assertEqual(result["unavailable"][0]["session_id"], "other_robot")

    def test_failure_is_visible_durable_and_can_be_explicitly_retried(self):
        with patch("qc_team_server.scan_session", side_effect=RuntimeError("cache offline")) as scan:
            self.queue.enqueue_missing_full_scans(self.rows)
            job = self.wait_job("failed")
            for _ in range(3):
                self.assertEqual(self.queue.enqueue_missing_full_scans(self.rows)["queued"], 0)
            self.assertEqual(scan.call_count, 1)
        report = self.catalog.qc.report(self.sid)
        self.assertEqual(report["overall_status"], "error")
        self.assertIn("cache offline", report["scan_error"])
        self.assertNotIn("report_revision", job)
        self.queue.executor.shutdown(wait=True)
        restarted = self.new_queue()
        self.assertEqual(restarted.enqueue_missing_full_scans(self.rows)["queued"], 0)
        self.assertEqual(restarted.get(self.sid)["id"], job["id"])
        with patch("qc_team_server.scan_session", return_value=self.report()):
            retried = restarted.submit(self.sid, "full")
            self.assertNotEqual(retried["id"], job["id"])
            self.wait_job(queue=restarted)

    def test_pending_jobs_recover_and_dedupe_after_restart(self):
        for old_status in ("queued", "running"):
            with self.subTest(old_status=old_status):
                self.queue.put({"id": "recover-" + old_status, "session_id": self.sid,
                                "mode": "full", "status": old_status, "automatic": True,
                                "source_identity": self.queue.source_identity(self.sid)})
                with patch("qc_team_server.scan_session", return_value=self.report()) as scan:
                    recovered = self.new_queue()
                    recovered.enqueue_missing_full_scans(self.rows)
                    self.assertEqual(self.wait_job(queue=recovered)["id"], "recover-" + old_status)
                    self.assertEqual(scan.call_count, 1)
                    recovered.executor.shutdown(wait=True)

    def test_background_server_scans_without_any_http_visit(self):
        with patch("qc_team_server.scan_session", return_value=self.report()) as scan:
            server = TeamServer(("127.0.0.1", 0), self.catalog, auto_scan_interval=1)
            try:
                job = self.wait_job(queue=server.scans)
                self.assertTrue(job["automatic"])
                self.assertEqual(scan.call_count, 1)
                self.assertEqual(self.catalog.qc.report(self.sid)["overall_status"], "needs_review")
                self.assertNotIn("reviewed_by", self.catalog.qc.report(self.sid))
            finally:
                server.server_close()
                server.scans.executor.shutdown(wait=True)

    def test_discovery_survives_catalog_failure(self):
        auto = AutomaticFullScans(self.catalog, self.queue, interval=1)
        visits = []
        def sessions():
            visits.append(True)
            if len(visits) == 1:
                raise OSError("mount offline")
            return {"sessions": self.rows}
        with patch.object(self.catalog, "list_sessions", side_effect=sessions), \
                patch("qc_team_server.scan_session", return_value=self.report()):
            auto.thread.start()
            try:
                self.wait_job()
            finally:
                auto.close()


if __name__ == "__main__":
    unittest.main()
