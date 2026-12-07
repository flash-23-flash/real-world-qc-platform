import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from test_timeline_index import make_fixture
from timeline_index import build_index
from qc_team_server import TeamCatalog, TeamServer


class QCTeamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        root = base / "recordings"
        self.session = make_fixture(root)
        cache = base / "cache"
        build_index(self.session, cache, lambda _: None)
        self.catalog = TeamCatalog(root, cache, Path(__file__).parent / "replay_static",
                                   base / "annotations", base / "qc",
                                   output_root=base / "episodes",
                                   converter=Path(__file__).with_name("mcap_to_episode.py"))
        self.catalog.workflow.assign(self.catalog.list_sessions()["sessions"],
                                     [{"id": "reviewer", "name": "Reviewer"}])
        self.server = TeamServer(("127.0.0.1", 0), self.catalog, auto_full_scan=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.token = self.server.annotation_token

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.scans.executor.shutdown(wait=True)
        self.thread.join(2)
        self.tmp.cleanup()

    def request(self, path, body=None, token=None):
        headers = {}
        if body is not None:
            headers = {"Origin": self.base, "Content-Type": "application/json",
                       "X-Annotation-Token": self.token if token is None else token}
        request = Request(self.base + path, headers=headers,
                          data=json.dumps(body).encode() if body is not None else None)
        try:
            response = urlopen(request, timeout=10)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def test_shared_board_and_conflict(self):
        code, board = self.request("/api/qc/workflow")
        self.assertEqual(code, 200)
        self.assertEqual(board["members"][0]["id"], "reviewer")
        self.assertEqual(len(board["assignments"]), 1)
        body = {"expected_version": 0, "document": {"operator": "Reviewer", "status": "draft", "segments": []}}
        code, result = self.request("/api/timeline/test_run/qc/document", body)
        self.assertEqual(code, 200)
        self.assertEqual(result["version"], 1)
        self.assertIn("workflow", result)
        self.assertNotEqual(result["workflow"]["status"], "queued")
        self.assertEqual(self.request("/api/timeline/test_run/qc/document", body)[0], 409)
        doc = self.request("/api/timeline/test_run/qc/document")[1]
        self.assertEqual(doc["version"], 1)

    def test_analytics_endpoint_exposes_read_only_summary_and_filters(self):
        code, data = self.request("/api/qc/analytics?start=2020-01-01&end=2030-01-01")
        self.assertEqual(code, 200)
        self.assertIn("summary", data)
        self.assertIn("daily", data)
        self.assertIn("failure_reasons", data)
        self.assertEqual(data["filters"]["start_date"], "2020-01-01")
        with urlopen(self.base + "/qc_analytics.html", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("数据分析", response.read().decode("utf-8"))

    def test_automatic_scan_status_is_read_only_and_observable(self):
        code, data = self.request("/api/qc/scans")
        self.assertEqual(code, 200)
        self.assertTrue(data["raw_read_only"])
        self.assertFalse(data["automatic_full_scans"]["enabled"])
        self.assertEqual(data["automatic_full_scans"]["interval_seconds"], 60)
        self.assertIsNone(data["automatic_full_scans"]["last_result"])
        self.assertIsNone(self.server.scans.get("test_run"))

    def test_objectnav_taxonomy_served_as_json(self):
        with urlopen(self.base + "/objectnav_categories.json", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get_content_type(), "application/json")
            taxonomy = json.load(response)
        self.assertTrue(taxonomy)

    def test_batch_titles_consistent_in_catalog_and_board(self):
        original = self.catalog.list_sessions()["sessions"][0]
        self.catalog.workflow.export_date = "20261007"
        titled = self.catalog.list_sessions()["sessions"][0]
        board = self.request("/api/qc/workflow")[1]
        self.assertEqual(board["assignments"][0]["title"], titled["title"])
        self.assertTrue(titled["title"].startswith("未知日期_待标注_"))
        self.assertEqual(titled["original_title"], original.get("original_title", original["title"]))
        self.assertEqual(titled.get("started_at"), original.get("started_at"))

    def test_scan_returns_promptly_and_runs_once(self):
        unblock = threading.Event()
        calls = []
        def scanner(*args):
            calls.append(args)
            unblock.wait(5)
            return {"mode": "full", "overall_status": "needs_review", "checks": [], "manual_checks": []}
        with patch("qc_team_server.scan_session", scanner):
            try:
                code, result = self.request("/api/timeline/test_run/qc/scan", {"mode": "full"})
                self.assertEqual(code, 202)
                duplicate = self.request("/api/timeline/test_run/qc/scan", {"mode": "full"})[1]
                self.assertEqual(result["job"]["id"], duplicate["job"]["id"])
                self.assertIn(self.request("/api/qc/scans/test_run")[1]["job"]["status"], {"queued", "running"})
            finally:
                unblock.set()
            for _ in range(100):
                state = self.request("/api/qc/scans/test_run")[1]
                if state["job"]["status"] == "succeeded":
                    break
                time.sleep(.01)
            self.assertEqual(state["job"]["status"], "succeeded")
            self.assertEqual(len(calls), 1)
            self.assertEqual(state["report"]["overall_status"], "needs_review")
            self.assertEqual(state["report"]["scan_job_id"], result["job"]["id"])
            self.assertEqual(state["job"]["report_revision"], state["report"]["report_revision"])
            # Later edits may retain the job provenance, but cannot masquerade
            # as its original output revision when a browser restores a draft.
            saved_revision = state["job"]["report_revision"]
            self.catalog.qc.save_report("test_run", dict(state["report"], reviewed_by="Colleague"))
            updated = self.request("/api/qc/scans/test_run")[1]
            self.assertEqual(updated["job"]["report_revision"], saved_revision)
            self.assertNotEqual(updated["report"]["report_revision"], saved_revision)

    def test_scan_failure_does_not_advertise_completed_report_revision(self):
        with patch("qc_team_server.scan_session", side_effect=ValueError("damaged MCAP")):
            code, _ = self.request("/api/timeline/test_run/qc/scan", {"mode": "full"})
            self.assertEqual(code, 202)
            for _ in range(100):
                state = self.request("/api/qc/scans/test_run")[1]
                if state["job"]["status"] == "failed":
                    break
                time.sleep(.01)
            self.assertEqual(state["job"]["status"], "failed")
            self.assertIn("damaged MCAP", state["job"]["error"])
            self.assertNotIn("report_revision", state["job"])

    def test_scan_rejects_bad_token_and_unknown_session(self):
        self.assertEqual(self.request("/api/timeline/test_run/qc/scan", {"mode": "full"}, "bad")[0], 403)
        self.assertEqual(self.request("/api/timeline/unknown/qc/scan", {"mode": "full"})[0], 404)
        self.assertIsNone(self.server.scans.get("test_run"))


if __name__ == "__main__":
    unittest.main()
