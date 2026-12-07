"""One-click QC completion is a single revision-checked approval transaction."""
from contextlib import closing
import concurrent.futures
import copy
import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from qc_store import QCConflict
from qc_workflow import QCWorkflow
import test_qc_workflow as fixtures
import test_qc_team_server as team_fixtures


def annotation_tags():
    return {"trajectory_length": "0-5m", "trajectory_type": "I", "turning_level": "无转弯",
            "narrow_passage": False, "obstacle_count": "0", "scene_type": "home",
            "task_label": "到达门口", "robot_type": "EX001", "difficult_obstacles": ["none"],
            "lighting": "natural", "brightness": "medium", "cross_room": False, "occlusion": False}


class CompletionTests(unittest.TestCase):
    setUp = fixtures.WorkflowTest.setUp
    tearDown = fixtures.WorkflowTest.tearDown

    def request_body(self):
        source = self.workflow._source("run1", self.reference)
        self.qc.save_report("run1", {"mode": "full", "overall_status": "needs_review", "duration_s": 10,
                    "source_fingerprint": source["fingerprint"], "source_episode_sha256": source["source_episode_sha256"],
                    "checks": [{"name": "boundary", "status": "pass"}],
                    "manual_checks": [{"name": "visual", "status": "needs_review"}]})
        report = self.qc.report("run1")
        return {"expected_version": 0, "report_revision": report["report_revision"], "reviewer": "reviewer",
                "confirm": True, "document": {"status": "draft", "notes": "existing notes", "tag_schema_version": 1,
                "segments": [{"id": "nav1", "task_type": "PointNav", "instruction": "go to the door",
                              "tags": annotation_tags(),
                              "markers": {"Nav_Start": 1, "Nav_Stop": 3}, "quality": "normal", "status": "draft",
                              "review": {"collision": False, "pause": False, "path_optimal": True}}]}}

    def complete(self, body):
        return self.workflow.complete("run1", body, self.reference)

    def assert_untouched(self, report):
        self.assertEqual(self.qc.document("run1", self.reference)["version"], 0)
        self.assertEqual(self.qc.report("run1"), report)

    def test_combines_document_report_and_queue_without_source_writes(self):
        before = hashlib.sha256(self.bag.read_bytes()).hexdigest()
        body = self.request_body()
        result = self.complete(body)
        self.assertTrue(result["qc_completed"])
        self.assertEqual(result["completion_blocker"], "")
        self.assertEqual(result["workflow"]["status"], "queued")
        self.assertEqual(result["version"], 1)
        self.assertEqual(result["document"]["status"], "approved")
        self.assertEqual(result["document"]["segments"][0]["status"], "approved")
        self.assertEqual(result["document"]["notes"], "existing notes")
        self.assertEqual(result["document"]["review_policy"], "human-confirm-v2")
        self.assertEqual(result["report"]["overall_status"], "pass")
        self.assertEqual(result["report"]["review_policy"], "human-confirm-v2")
        self.assertEqual(result["report"]["manual_checks"][0]["status"], "needs_review")
        self.assertEqual(result["report"]["reviewed_by"], "reviewer")
        self.assertNotEqual(result["report"]["report_revision"], body["report_revision"])
        self.assertEqual(hashlib.sha256(self.bag.read_bytes()).hexdigest(), before)
        board = self.workflow.board(self.sessions)
        self.assertTrue(board["assignments"][0]["qc_completed"])
        self.assertEqual(board["summary"]["passed"], 1)

    def test_confirmation_navigation_and_task_basics_remain_required(self):
        baseline = self.request_body()
        changes = [lambda b: b.update(confirm=False), lambda b: b.update(reviewer=""),
                   lambda b: b["document"].update(segments=[]),
                   lambda b: b["document"]["segments"][0]["review"].update(collision="false"),
                   lambda b: b["document"]["segments"][0].update(instruction=""),
                   lambda b: b["document"]["segments"][0].update(task_type="PersonFollowing"),
                   lambda b: b["document"]["segments"][0].update(task_type="ObjectNav"),
                   lambda b: b["document"]["segments"][0].update(markers={"Nav_Start": 1, "Nav_Stop": 12}),
                   lambda b: b["document"]["segments"][0].update(markers={"Nav_Start": 3, "Nav_Stop": 1}),
                   lambda b: b["document"]["segments"][0].update(markers={"Nav_Start": 1, "Nav_Stop": 1}),
                   lambda b: b["document"]["segments"][0].update(markers={"Nav_Start": float("nan"), "Nav_Stop": 3}),
                   lambda b: b["document"]["segments"][0].update(markers={"Nav_Start": 1, "Nav_Stop": float("inf")})]
        report = self.qc.report("run1")
        for change in changes:
            body = copy.deepcopy(baseline)
            change(body)
            with self.assertRaises(ValueError):
                self.complete(body)
            self.assert_untouched(report)

    def test_explicit_flat_browser_flags_are_supported(self):
        body = self.request_body()
        segment = body["document"]["segments"][0]
        segment.pop("review")
        segment.update(collision=False, stalled=False, non_optimal_path=False)
        self.assertTrue(self.complete(body)["qc_completed"])

    def test_objectnav_explicit_visible_reachable_and_category_are_preserved(self):
        body = self.request_body()
        segment = body["document"]["segments"][0]
        segment.update(task_type="ObjectNav", object_visible=True, object_reachable=True, category_id=7, category="Chair")
        self.assertTrue(self.complete(body)["qc_completed"])

    def test_overall_confirmation_preserves_optional_and_adverse_labels(self):
        body = self.request_body()
        template = body["document"]["segments"][0]
        body["document"]["segments"] = []
        for index, quality in enumerate(("pending", "flawed", "error", "normal")):
            review = {"collision": (None, True, False, None)[index],
                      "pause": (True, None, False, None)[index],
                      "path_optimal": (None, False, True, None)[index], "notes": "keep finding"}
            segment = copy.deepcopy(template)
            segment.update(id=f"nav{index}", task_type="ObjectNav", quality=quality,
                           category="SnackRack", object_visible=False, object_reachable=False,
                           review=review, tags={**annotation_tags(), "dynamic_obstacles": None, "static_obstacles": None})
            body["document"]["segments"].append(segment)
        result = self.complete(body)
        self.assertTrue(result["qc_completed"])
        self.assertEqual(result["workflow"]["status"], "queued")
        for submitted, saved in zip(body["document"]["segments"], result["document"]["segments"]):
            for key in ("quality", "review", "category", "object_visible", "object_reachable"):
                self.assertEqual(saved[key], submitted[key], key)
            self.assertIsNone(saved["tags"]["dynamic_obstacles"])
            self.assertIsNone(saved["tags"]["static_obstacles"])

    def test_legacy_operation_times_and_independent_navigation_intervals_do_not_block(self):
        body = self.request_body()
        template = body["document"]["segments"][0]
        template["markers"].update(Manu_Start=0, Manu_Stop=0)
        second = copy.deepcopy(template)
        second.update(id="nav2", markers={"Nav_Start": 0.5, "Nav_Stop": 2.5,
                                           "Manu_Start": 100, "Manu_Stop": 2})
        body["document"]["segments"].append(second)
        result = self.complete(body)
        self.assertTrue(result["qc_completed"])
        self.assertEqual(result["workflow"]["status"], "queued")
        self.assertEqual([s["markers"] for s in result["document"]["segments"]],
                         [s["markers"] for s in body["document"]["segments"]])

    def test_document_and_report_conflicts_do_not_partially_approve(self):
        body = self.request_body()
        self.qc.save_document("run1", {"expected_version": 0, "operator": "other", "segments": []}, self.reference)
        report = self.qc.report("run1")
        with self.assertRaises(QCConflict):
            self.complete(body)
        self.assertEqual(self.qc.report("run1"), report)
        self.assertEqual(self.qc.document("run1", self.reference)["document"]["status"], "draft")
        body["expected_version"] = 1
        self.qc.save_report("run1", report)
        current = self.qc.report("run1")
        with self.assertRaises(QCConflict):
            self.complete(body)
        self.assertEqual(self.qc.report("run1"), current)
        self.assertEqual(self.qc.document("run1", self.reference)["version"], 1)

    def test_unfinished_scan_reports_cannot_be_confirmed(self):
        body = self.request_body()
        initial = self.qc.report("run1")
        for changes in ({"overall_status": "running"}, {"mode": "sampled"}, {"checks": []}):
            report = self.qc.save_report("run1", {**initial, **changes})
            body["report_revision"] = report["report_revision"]
            with self.assertRaises(ValueError):
                self.complete(body)
            self.assert_untouched(report)

    def test_advisory_findings_are_retained_and_can_be_human_confirmed(self):
        body = self.request_body()
        checks = [{"name": "timestamp_sequence", "status": "fail", "message": "backwards timestamp"},
                  {"name": "frame_rate", "status": "needs_review", "message": "baseline not set"}]
        manual = [{"name": "visual", "status": "fail", "message": "old finding must not be rewritten"}]
        report = self.qc.save_report("run1", {**self.qc.report("run1"), "overall_status": "fail",
                                            "checks": checks, "manual_checks": manual})
        body["report_revision"] = report["report_revision"]
        result = self.complete(body)
        self.assertTrue(result["qc_completed"])
        self.assertEqual(result["report"]["checks"], checks)
        self.assertEqual(result["report"]["manual_checks"], manual)
        self.assertEqual(result["report"]["overall_status"], "pass")
        self.assertEqual(result["report"]["automatic_status"], "fail")
        self.assertTrue(result["report"]["accepted_findings"])
        self.assertTrue(self.workflow.board(self.sessions)["assignments"][0]["qc_completed"])
        self.assertEqual(result["workflow"]["status"], "queued")

    def test_malformed_or_unfinished_check_statuses_do_not_become_human_confirmation(self):
        body = self.request_body()
        initial = self.qc.report("run1")
        for status in (None, "error", "running", "unknown"):
            report = self.qc.save_report("run1", dict(initial, checks=[{"name": "timestamp_sequence", "status": status}]))
            body["report_revision"] = report["report_revision"]
            with self.assertRaisesRegex(ValueError, "timestamp_sequence"):
                self.complete(body)
            self.assert_untouched(report)

    def test_legacy_approval_with_unresolved_checks_stays_blocked(self):
        body = self.request_body()
        initial = self.qc.report("run1")
        self.qc.save_report("run1", dict(initial, overall_status="pass", reviewed_by="legacy", reviewed_at="2026-10-09",
                                        checks=[{"name": "timestamp_sequence", "status": "needs_review"}],
                                        manual_checks=[{"name": "visual", "status": "pass"}]))
        doc = copy.deepcopy(body["document"])
        doc.update(expected_version=0, operator="legacy", status="approved")
        doc["segments"][0]["status"] = "approved"
        self.qc.save_document("run1", doc, self.reference)
        self.assertFalse(self.workflow.board(self.sessions)["assignments"][0]["qc_completed"])
        self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "blocked")

    def test_corrupt_source_checks_cannot_be_overridden(self):
        body = self.request_body()
        initial = self.qc.report("run1")
        for name in ("mcap_boundary", "recording_closed", "mcap_summary", "source_files",
                     "source_metadata_stable", "source_files_stable"):
            with self.subTest(name=name):
                report = self.qc.save_report("run1", {**initial, "overall_status": "fail",
                                                    "checks": [{"name": name, "status": "fail"}]})
                body["report_revision"] = report["report_revision"]
                with self.assertRaises(ValueError):
                    self.complete(body)
                self.assert_untouched(report)

    def test_draft_save_cannot_forge_or_reuse_human_confirmation_policy(self):
        result = self.complete(self.request_body())
        document = copy.deepcopy(result["document"])
        document.update(expected_version=result["version"], status="draft", review_policy="human-confirm-v2")
        document["segments"][0]["quality"] = "pending"
        saved = self.qc.save_document("run1", document, self.reference)
        self.assertNotEqual(saved.get("review_policy"), "human-confirm-v2")
        self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "blocked")
        document.update(expected_version=saved["version"], status="approved")
        saved = self.qc.save_document("run1", document, self.reference)
        self.assertNotEqual(saved.get("review_policy"), "human-confirm-v2")
        self.assertEqual(self.workflow.reconcile("run1", self.reference)["status"], "blocked")

    def test_explicit_human_acceptance_relaxes_production_duration_and_distance_only(self):
        self.complete(self.request_body())
        workflow = QCWorkflow(self.qc, self.root / "episodes", Path(__file__).with_name("mcap_to_internnav.py"))
        config = workflow._payload("run1", self.reference)["config"]
        self.assertEqual(config["min_duration_s"], 0)
        self.assertEqual(config["min_path_length_m"], 0)
        self.assertEqual(config["objectnav_min_path_length_m"], 0)
        self.assertEqual(config["sync_tolerance_ms"], 60)

    def test_first_completion_rejects_episode_metadata_changed_since_scan(self):
        body = self.request_body()
        report = self.qc.report("run1")
        path = self.session / "episode.json"
        metadata = json.loads(path.read_text())
        metadata["instruction"] = "changed after scan"
        path.write_text(json.dumps(metadata), encoding="utf-8")
        fresh = self.workflow._reference("run1", self.session.relative_to(self.raw).as_posix())
        with self.assertRaisesRegex(ValueError, "元信息"):
            self.workflow.complete("run1", body, fresh)
        self.assert_untouched(report)

    def test_legacy_unbound_report_requires_rescan_even_after_saving_new_draft(self):
        body = self.request_body()
        report = self.qc.report("run1")
        report.pop("source_episode_sha256")
        report = self.qc.save_report("run1", report)
        body["report_revision"] = report["report_revision"]
        with self.assertRaisesRegex(ValueError, "重新运行一次全量检查"):
            self.complete(body)
        self.assert_untouched(report)
        self.qc.save_document("run1", {"expected_version": 0, **body["document"]}, self.reference)
        body["expected_version"] = 1
        with self.assertRaisesRegex(ValueError, "重新运行一次全量检查"):
            self.complete(body)
        self.assertEqual(self.qc.document("run1", self.reference)["version"], 1)
        self.assertEqual(self.qc.report("run1"), report)

    def test_scan_queued_running_or_failed_blocks_completion(self):
        body = self.request_body()
        report = self.qc.report("run1")
        path = self.qc.root / "scan_jobs.sqlite3"
        with closing(sqlite3.connect(path)) as con, con:
            con.execute("CREATE TABLE scans(session_id TEXT PRIMARY KEY,body TEXT)")
        for status in ("queued", "running", "failed"):
            with closing(sqlite3.connect(path)) as con, con:
                con.execute("INSERT OR REPLACE INTO scans VALUES (?,?)", ("run1", json.dumps({"status": status})))
            with self.assertRaises(ValueError):
                self.complete(body)
            self.assert_untouched(report)

    def test_source_change_rolls_back_both_approvals(self):
        body = self.request_body()
        report = self.qc.report("run1")
        self.bag.write_bytes(self.bag.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "原始录制"):
            self.complete(body)
        self.assert_untouched(report)

    def test_database_error_between_document_and_report_rolls_back_document(self):
        body = self.request_body()
        report = self.qc.report("run1")
        with closing(self.qc._connect()) as con, con:
            con.execute("CREATE TRIGGER reject_report BEFORE UPDATE ON reports BEGIN SELECT RAISE(ABORT,'simulated failure'); END")
        with self.assertRaises(sqlite3.DatabaseError):
            self.complete(body)
        self.assert_untouched(report)

    def test_concurrent_submissions_have_one_commit_and_one_conflict(self):
        body = self.request_body()
        def submit(_):
            try:
                return self.complete(body)
            except QCConflict:
                return "conflict"
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(submit, range(2)))
        self.assertEqual(results.count("conflict"), 1)
        self.assertEqual(self.qc.document("run1", self.reference)["version"], 1)

    def test_conversion_failure_does_not_undo_qc_completion(self):
        result = self.complete(self.request_body())
        with closing(self.workflow._connect()) as con, con:
            con.execute("UPDATE jobs SET status='failed',error='converter failed' WHERE id=?", (result["workflow"]["job_id"],))
            con.execute("UPDATE current_jobs SET status='failed',reason='converter failed' WHERE session_id='run1'")
        self.workflow.converter = self.root / "unavailable_converter.py"
        board = self.workflow.board(self.sessions)
        self.assertTrue(board["assignments"][0]["qc_completed"])
        self.assertEqual(board["assignments"][0]["conversion"]["status"], "failed")
        self.assertEqual(board["summary"]["passed"], 1)

    def test_enqueue_failure_reports_saved_completion_for_worker_retry(self):
        with patch.object(self.workflow, "reconcile", side_effect=sqlite3.OperationalError("busy")):
            result = self.complete(self.request_body())
        self.assertTrue(result["qc_completed"])
        self.assertEqual(result["workflow"]["status"], "pending")

    def test_board_does_not_trust_approved_empty_document(self):
        body = self.request_body()
        self.qc.review_report("run1", {"reviewer": "old", "approved": True, "expected_revision": body["report_revision"]})
        self.qc.save_document("run1", {"expected_version": 0, "status": "approved", "operator": "old", "segments": []}, self.reference)
        with patch.object(self.workflow, "_source") as source:
            board = self.workflow.board(self.sessions)
        source.assert_not_called()
        self.assertFalse(board["assignments"][0]["qc_completed"])
        self.assertIn("任务段", board["assignments"][0]["completion_blocker"])


class CompletionHTTPTests(unittest.TestCase):
    setUp = team_fixtures.QCTeamTests.setUp
    tearDown = team_fixtures.QCTeamTests.tearDown
    request = team_fixtures.QCTeamTests.request

    def body(self):
        reference = self.catalog.workflow_reference("test_run")
        source = self.catalog.workflow._source("test_run", reference)
        report = self.catalog.qc.save_report("test_run", {
            "mode": "full", "overall_status": "needs_review", "duration_s": 10,
            "source_fingerprint": source["fingerprint"], "source_episode_sha256": source["source_episode_sha256"],
            "checks": [{"name": "boundary", "status": "pass"}],
            "manual_checks": [{"name": "visual", "status": "needs_review"}]})
        return {"confirm": True, "expected_version": 0, "report_revision": report["report_revision"], "reviewer": "Reviewer",
                "document": {"tag_schema_version": 1, "segments": [{"id": "nav1", "task_type": "PointNav", "instruction": "go to door",
                    "tags": annotation_tags(),
                    "quality": "normal", "markers": {"Nav_Start": 1, "Nav_Stop": 3},
                    "review": {"collision": False, "pause": False, "path_optimal": True}}]}}

    def test_complete_endpoint_queues_and_conflict_is_409(self):
        body = self.body()
        code, result = self.request("/api/timeline/test_run/qc/complete", body)
        self.assertEqual(code, 200, result)
        self.assertTrue(result["qc_completed"])
        self.assertEqual(result["workflow"]["status"], "queued")
        code, conflict = self.request("/api/timeline/test_run/qc/complete", body)
        self.assertEqual(code, 409, conflict)
        self.assertEqual(conflict["current"]["version"], 1)
        board = self.request("/api/qc/workflow")[1]
        self.assertTrue(board["assignments"][0]["qc_completed"])
        self.assertEqual(board["assignments"][0]["segment_count"], 1)
        self.assertEqual(board["assignments"][0]["scan_status"], "succeeded")

    def test_complete_rejects_bad_token_unknown_session_and_missing_fields(self):
        body = self.body()
        self.assertEqual(self.request("/api/timeline/test_run/qc/complete", body, "bad")[0], 403)
        self.assertEqual(self.request("/api/timeline/unknown/qc/complete", body)[0], 404)
        body["document"]["segments"] = []
        code, result = self.request("/api/timeline/test_run/qc/complete", body)
        self.assertEqual(code, 400, result)
        self.assertIn("任务段", result["error"])
        self.assertEqual(self.catalog.qc.document("test_run", {})["version"], 0)

    def test_http_complete_accepts_optional_labels_and_operation_time_conflicts(self):
        body = self.body()
        segment = body["document"]["segments"][0]
        segment.update(quality="pending", review={"collision": None, "pause": True, "path_optimal": None})
        segment["markers"].update(Manu_Start=0, Manu_Stop=0)
        code, result = self.request("/api/timeline/test_run/qc/complete", body)
        self.assertEqual(code, 200, result)
        self.assertTrue(result["qc_completed"])
        self.assertEqual(result["document"]["review_policy"], "human-confirm-v2")
        saved = result["document"]["segments"][0]
        self.assertEqual(saved["quality"], "pending")
        self.assertEqual(saved["review"]["pause"], True)
        self.assertIsNone(saved["review"]["collision"])
        self.assertIsNone(saved["review"]["path_optimal"])
        self.assertEqual(saved["markers"]["Manu_Start"], 0)
        self.assertEqual(result["workflow"]["status"], "queued")

    def test_http_draft_cannot_inject_relaxed_approval_policy(self):
        body = self.body()
        document = body["document"]
        document.update(review_policy="human-confirm-v2", status="draft", operator="client")
        document["segments"][0]["quality"] = "pending"
        code, result = self.request("/api/timeline/test_run/qc/document", {
            "expected_version": 0, "document": document})
        self.assertEqual(code, 200, result)
        self.assertNotEqual(result["document"].get("review_policy"), "human-confirm-v2")
        self.assertFalse(self.request("/api/qc/workflow")[1]["assignments"][0]["qc_completed"])
        document["status"] = "approved"
        code, result = self.request("/api/timeline/test_run/qc/document", {
            "expected_version": 1, "document": document})
        self.assertEqual(code, 400, result)
        self.assertEqual(self.catalog.qc.document("test_run", {})["version"], 1)

    def test_complete_retains_host_origin_length_and_token_guards(self):
        body = json.dumps(self.body()).encode("utf-8")
        host = f"127.0.0.1:{self.server.server_port}"
        good = [("Host", host), ("Origin", "http://" + host), ("Content-Type", "application/json"),
                ("X-Annotation-Token", self.token), ("Content-Length", str(len(body)))]
        cases = [
            ([pair if pair[0] != "Host" else ("Host", "untrusted.example") for pair in good], 403),
            ([pair if pair[0] != "Origin" else ("Origin", "http://untrusted.example") for pair in good], 403),
            (good + [("X-Annotation-Token", self.token)], 403),
            (good + [("Origin", "http://" + host)], 403),
            (good + [("Content-Length", str(len(body)))], 411),
            (good + [("Transfer-Encoding", "chunked")], 411),
            ([pair if pair[0] != "Content-Length" else ("Content-Length", "524289") for pair in good], 413),
            ([pair if pair[0] != "Content-Type" else ("Content-Type", "text/plain") for pair in good], 415),
        ]
        for headers, expected in cases:
            con = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
            try:
                con.putrequest("POST", "/api/timeline/test_run/qc/complete", skip_host=True)
                for name, value in headers:
                    con.putheader(name, value)
                con.endheaders(body)
                response = con.getresponse()
                response.read()
                self.assertEqual(response.status, expected, headers)
            finally:
                con.close()
        self.assertEqual(self.catalog.qc.document("test_run", {})["version"], 0)

    def test_team_legacy_approvals_are_rejected_without_changing_either_state(self):
        body = self.body()
        report = self.catalog.qc.report("test_run")
        for path, request in (
            ("report", {"approved": True, "reviewer": "old-client", "expected_revision": report["report_revision"]}),
            ("document", {"expected_version": 0, "document": {**body["document"], "status": "approved", "operator": "old-client"}}),
        ):
            code, result = self.request(f"/api/timeline/test_run/qc/{path}", request)
            self.assertEqual(code, 400, result)
            self.assertIn("统一提交", result["error"])
            self.assertEqual(self.catalog.qc.report("test_run"), report)
            self.assertEqual(self.catalog.qc.document("test_run", {})["version"], 0)

    def test_team_legacy_draft_and_negative_review_remain_supported(self):
        body = self.body()
        code, saved = self.request("/api/timeline/test_run/qc/document", {
            "expected_version": 0, "document": {**body["document"], "operator": "old-client", "status": "draft"}})
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved["document"]["status"], "draft")
        self.assertEqual(saved["version"], 1)
        code, review = self.request("/api/timeline/test_run/qc/report", {
            "approved": False, "reviewer": "old-client", "expected_revision": body["report_revision"]})
        self.assertEqual(code, 200, review)
        self.assertEqual(review["report"]["overall_status"], "needs_review")
        self.assertEqual(self.catalog.qc.document("test_run", {})["version"], 1)


if __name__ == "__main__":
    unittest.main()
