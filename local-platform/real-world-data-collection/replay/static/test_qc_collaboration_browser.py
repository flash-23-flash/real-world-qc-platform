"""Isolated browser regressions. All APIs are mocked; no recording/QC data is written.

Run with the workspace Playwright environment:
  .tmp/vln-replay-tools/Scripts/python.exe <this-file>
"""
import json
import os
from pathlib import Path
import unittest
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright, expect


class SharedQCFrontendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        executable = os.environ.get("QC_TEST_BROWSER", r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        options = {"headless": True}
        if Path(executable).is_file():
            options["executable_path"] = executable
        cls.browser = cls.playwright.chromium.launch(**options)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.version = 1
        self.workflow_available = True
        self.conflict = False
        self.complete_error = None
        self.complete_conversion_status = "queued"
        self.job = None
        self.mutations = []
        self.report = {"overall_status": "needs_review", "mode": "full", "manual_checks": [{"label": "Check trajectory"}], "checks": [{"label": "Intact", "status": "pass"}], "report_revision": "report-v1", "duration_s": 360, "created_at": "2026-10-09T01:00:00Z"}
        self.document = {"status": "draft", "operator": "", "segments": []}
        self.members = [{"id": "morris", "name": "Morris"}, {"id": "flash", "name": "flash"}]
        self.assignments = [
            {"session_id": "demo", "assignee": "morris", "title": "Demo navigation", "robot_id": "90", "duration_s": 360, "document_status": "draft", "document_version": 1, "report_status": "needs_review", "conversion": {"status": "not_eligible"}},
            {"session_id": "demo2", "assignee": "morris", "duration_s": 60, "document_status": "approved", "report_status": "pass", "conversion": {"status": "ready", "output": "/cpfs/episodes/demo2"}},
            {"session_id": "demo3", "assignee": "flash", "duration_s": 90, "conversion": {"status": "failed", "error": "decode failed"}},
        ]
        self.page.route("http://qc.test/**", self.route)
        self.page.goto("http://qc.test/?session=demo")
        expect(self.page.locator("#qc-team-message")).to_contain_text("3 / 3")
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("v1")
        expect(self.page.locator("#qc-add-segment")).to_be_enabled()

    def tearDown(self):
        self.assertEqual([], self.errors)
        self.context.close()

    def route(self, route):
        path = urlparse(route.request.url).path
        if route.request.method not in {"GET", "HEAD"}:
            self.mutations.append((path, route.request.post_data_json))
        body, code = {}, 200
        if path == "/api/qc/workflow":
            if not self.workflow_available:
                code, body = 404, {"error": "Legacy mode"}
            else:
                body = {"members": self.members, "assignments": self.assignments}
        elif path == "/api/timeline/health":
            body = {"ok": True, "qc_enabled": True, "annotations_enabled": True}
        elif path == "/api/timeline/sessions":
            body = {"sessions": [], "storage_mode": "cpfs"}
        elif path == "/api/timeline/demo/qc/document":
            if route.request.method == "POST":
                if self.conflict or route.request.post_data_json["expected_version"] != self.version:
                    code, body = 409, {"error": "Version conflict"}
                else:
                    self.version += 1
                    self.document = route.request.post_data_json["document"]
            if code == 200:
                body = {"document": self.document, "version": self.version, "csrf_token": "test-token"}
        elif path == "/api/timeline/demo/qc/report":
            body = {"report": self.report}
        elif path == "/api/timeline/demo/qc/complete":
            request = route.request.post_data_json
            if self.conflict or request["expected_version"] != self.version or request["report_revision"] != self.report["report_revision"]:
                code, body = 409, {"error": "Version conflict"}
            elif self.complete_error:
                code, body = 400, {"error": self.complete_error}
            else:
                self.version += 1
                self.document = request["document"]
                self.document["status"] = "approved"
                for segment in self.document["segments"]:
                    segment["status"] = "approved"
                self.document["review_policy"] = "human-confirm-v2"
                self.report.update(overall_status="pass", review_policy="human-confirm-v2", reviewed_by=request["reviewer"], report_revision="report-v2")
                self.assignments[0].update(qc_completed=True, document_status="approved", report_status="pass",
                                           document_version=self.version, title="20261007_PointNav_reviewed",
                                           conversion={"status": self.complete_conversion_status})
                body = {"document": self.document, "version": self.version, "report": self.report,
                        "workflow": {"status": self.complete_conversion_status}, "qc_completed": True}
        elif path == "/api/timeline/demo/qc/scan":
            self.job = {"id": "job-1", "status": "queued"}
            code, body = 202, {"job": self.job}
        elif path == "/api/qc/scans/demo":
            body = {"job": self.job, "report": self.report if self.job and self.job["status"] in {"completed", "succeeded"} else None}
        elif path.endswith("/qc/versions"):
            body = {"versions": []}
        elif path.endswith("/qc/document"):
            body = {"document": {"status": "draft", "segments": []}, "version": 0, "csrf_token": "test-token"}
        elif path.endswith("/annotation"):
            body = {"csrf_token": "test-token", "annotation": {"instruction": "", "status": "draft"}, "version": 0}
        elif not path.startswith("/api/"):
            filename = "qc.html" if path == "/" else path.lstrip("/")
            file = Path(__file__).parent / filename
            if file.is_file() and file.parent == Path(__file__).parent:
                mime = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".json": "application/json"}.get(file.suffix, "text/plain")
                route.fulfill(status=200, content_type=f"{mime}; charset=utf-8", body=file.read_bytes())
                return
            code = 404
        route.fulfill(status=code, content_type="application/json", body=json.dumps(body))

    def test_assignment_filter_identity_and_results(self):
        expect(self.page.locator(".qc-member-card")).to_have_count(2)
        self.page.locator("#qc-team-operator").select_option("morris")
        expect(self.page.locator("#qc-team-rows tr")).to_have_count(2)
        expect(self.page.locator("#qc-author")).to_have_value("Morris")
        expect(self.page.locator("#qc-reviewer")).to_have_count(0)
        expect(self.page.locator("#qc-team-rows")).to_contain_text("/cpfs/episodes/demo2")
        self.page.locator(".qc-team-summary > summary").click()
        self.page.locator(".qc-member-card").filter(has_text="flash").click()
        expect(self.page.locator("#qc-team-operator")).to_have_value("morris")
        expect(self.page.locator("#qc-team-rows tr")).to_have_count(1)
        expect(self.page.locator("#qc-team-rows")).to_contain_text("decode failed")
        self.page.locator("#qc-team-scope").select_option("all")
        self.page.locator("#qc-team-status").select_option("ready")
        expect(self.page.locator("#qc-team-rows tr")).to_have_count(1)
        expect(self.page.locator("#qc-team-rows")).to_contain_text("demo2")

    def stored_drafts(self, page=None):
        return (page or self.page).evaluate("() => Object.keys(localStorage).filter(key => key.startsWith('vln.qc.draft.v1:')).map(key => ({key, ...JSON.parse(localStorage.getItem(key))}))")

    def test_removed_saved_identity_returns_to_all_tasks_and_clears_workbench_owner(self):
        for retired in ("kyle", "sergio", "luke_chang"):
            with self.subTest(retired=retired):
                self.page.evaluate("id => { localStorage.clear(); localStorage.setItem('vln.qc.declared-reviewer.v1', id); }", retired)
                self.reload_draft()
                # The first workflow response can arrive during document load.
                self.page.evaluate("() => VLNQCCollaboration.refresh()")
                expect(self.page.locator("#qc-team-operator")).to_have_value("")
                expect(self.page.locator("#qc-team-scope")).to_have_value("all")
                expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(3)
                self.assertIsNone(self.page.evaluate("localStorage.getItem('vln.qc.declared-reviewer.v1')"))
                self.page.locator("#qc-add-segment").click()
                self.page.locator('[data-key="instruction"]').last.fill("未选择身份的新草稿")
                self.assertTrue(self.stored_drafts())
                self.assertTrue(all(draft["reviewer_id"] == "" for draft in self.stored_drafts()))
        self.assertEqual([], self.mutations)

    def test_roster_change_keeps_retired_reviewers_draft_in_its_original_branch(self):
        self.page.locator("#qc-team-operator").select_option("morris")
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="instruction"]').fill("Morris 的未保存内容")
        self.page.locator("#qc-team-operator").focus()
        self.members = [self.members[1]]
        for assignment in self.assignments:
            assignment["assignee"] = "flash"
        self.page.evaluate("() => VLNQCCollaboration.refresh()")
        expect(self.page.locator("#qc-team-operator")).to_have_value("")
        expect(self.page.locator("#qc-team-operator option")).to_have_count(2)
        expect(self.page.locator("#qc-team-scope")).to_have_value("all")
        expect(self.page.locator(".qc-member-card")).to_have_count(1)
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(3)
        expect(self.page.locator(".qc-segment")).to_have_count(0)
        retained = self.stored_drafts()
        self.assertTrue(retained)
        self.assertTrue(all(draft["reviewer_id"] == "morris" for draft in retained))
        self.assertEqual(retained[-1]["document"]["segments"][0]["instruction"], "Morris 的未保存内容")
        self.page.locator("#qc-team-operator").select_option("flash")
        expect(self.page.locator(".qc-segment")).to_have_count(0)
        self.assertEqual(retained, self.stored_drafts())
        self.assertEqual([], self.mutations)

    def test_roster_change_defers_identity_switch_until_active_request_finishes(self):
        self.page.locator("#qc-team-operator").select_option("morris")
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="instruction"]').fill("保存完成前保持原身份")
        held = []
        self.page.route("http://qc.test/api/timeline/demo/qc/document", lambda route: held.append(route) if route.request.method == "POST" else self.route(route))
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-save")).to_be_disabled()
        self.members = [self.members[1]]
        self.page.evaluate("() => VLNQCCollaboration.refresh()")
        expect(self.page.locator("#qc-team-scope")).to_have_value("all")
        self.assertEqual("morris", self.page.evaluate("localStorage.getItem('vln.qc.declared-reviewer.v1')"))
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("保存完成前保持原身份")
        self.assertEqual(1, len(held))
        held[0].fulfill(status=409, content_type="application/json", body=json.dumps({"error": "Version conflict"}))
        expect(self.page.locator("#qc-save")).to_be_enabled()
        self.page.evaluate("() => VLNQCCollaboration.refresh()")
        self.assertIsNone(self.page.evaluate("localStorage.getItem('vln.qc.declared-reviewer.v1')"))
        expect(self.page.locator(".qc-segment")).to_have_count(0)
        self.assertTrue(all(draft["reviewer_id"] == "morris" for draft in self.stored_drafts()))
        self.assertEqual(self.stored_drafts()[-1]["document"]["segments"][0]["instruction"], "保存完成前保持原身份")

    def dated_assignments(self):
        self.assignments[0].update(recorded_date="2026-10-04", recorded_date_source="started_at",
                                   title="20261007_PointNav_Demo navigation")
        self.assignments[1].update(recorded_date="2026-10-05", recorded_date_source="session_id",
                                   title="20261007_ObjectNav_Task two")
        self.assignments[2].update(recorded_date=None, recorded_date_source="unknown",
                                   title="20261007_PointNav_Date unknown")
        self.page.locator("#qc-team-refresh").click()
        expect(self.page.locator('[data-session-id="demo"] .qc-team-recorded-date')).to_have_text("录制：2026-10-04")

    def test_date_filter_uses_original_date_and_combines_with_scope_status_query(self):
        self.dated_assignments()
        self.page.locator("#qc-team-date-from").fill("2026-10-04")
        self.page.locator("#qc-team-date-to").fill("2026-10-05")
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(2)
        expect(self.page.locator("#qc-team-message")).to_contain_text("已排除 1 条日期未知记录")
        self.page.locator("#qc-team-operator").select_option("morris")
        self.page.locator("#qc-team-status").select_option("ready")
        self.page.locator("#qc-team-query").fill("Task two")
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(1)
        expect(self.page.locator("#qc-team-rows")).to_contain_text("来自记录 ID")
        self.page.locator("#qc-team-date-to").fill("2026-10-04")
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(0)
        self.assertEqual([], self.mutations)

    def test_date_filter_inclusive_bounds_clear_and_unknown_dates(self):
        self.dated_assignments()
        self.page.locator("#qc-team-date-to").fill("2026-10-04")
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(1)
        expect(self.page.locator("#qc-team-rows")).to_contain_text("Demo navigation")
        self.page.locator("#qc-team-date-clear").click()
        self.page.locator("#qc-team-date-from").fill("2026-10-05")
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(1)
        expect(self.page.locator("#qc-team-rows")).to_contain_text("Task two")
        self.page.locator("#qc-team-date-clear").click()
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(3)
        expect(self.page.locator("#qc-team-rows")).to_contain_text("录制日期未知")
        expect(self.page.locator("#qc-team-date-from")).to_have_value("")
        expect(self.page.locator("#qc-team-date-to")).to_have_value("")
        self.assertEqual([], self.mutations)

    def test_date_filter_reversed_range_has_actionable_error(self):
        self.dated_assignments()
        self.page.locator("#qc-team-date-from").fill("2026-10-06")
        self.page.locator("#qc-team-date-to").fill("2026-10-04")
        expect(self.page.locator("#qc-team-message")).to_contain_text("结束日期不能早于开始日期")
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(0)
        self.page.locator("#qc-team-date-clear").click()
        expect(self.page.locator("#qc-team-message")).to_have_attribute("data-state", "ready")
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(3)

    def test_date_filter_survives_refresh_without_changing_dirty_annotation(self):
        self.dated_assignments()
        self.fill_valid_unsaved_pointnav()
        self.page.locator("#qc-team-date-from").fill("2026-10-05")
        self.page.locator("#qc-team-date-to").fill("2026-10-05")
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(1)
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")
        self.page.locator("#qc-team-refresh").click()
        expect(self.page.locator("#qc-team-date-from")).to_have_value("2026-10-05")
        self.reload_draft()
        expect(self.page.locator("#qc-team-date-from")).to_have_value("2026-10-05")
        expect(self.page.locator("#qc-team-date-to")).to_have_value("2026-10-05")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")
        self.assertEqual([], self.mutations)

    def test_batch_date_is_not_a_recording_date_fallback(self):
        self.dated_assignments()
        self.page.locator("#qc-team-date-from").fill("2026-10-07")
        self.page.locator("#qc-team-date-to").fill("2026-10-07")
        expect(self.page.locator("#qc-team-rows tr[data-session-id]")).to_have_count(0)
        expect(self.page.locator("#qc-team-message")).to_contain_text("0 / 3")

    def reload_draft(self):
        self.page.reload()
        expect(self.page.locator("#qc-add-segment")).to_be_enabled()

    def test_draft_auto_recovers_all_fields_after_browser_refresh(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator('[data-key="task_type"]').select_option("ObjectNav")
        self.page.locator('[data-key="object_category_choice"]').select_option("other")
        self.page.locator('[data-key="object_category"]').fill("自定义取餐台")
        self.page.locator('[data-key="room_type"]').select_option("office")
        self.page.locator('[data-key="narrow_passage"]').check()
        self.page.locator('[data-key="quality_notes"]').fill("待确认边界；不是审核通过")
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("草稿已保存在本机")
        self.reload_draft()
        expect(self.page.locator("#qc-shared-notice")).to_contain_text("已恢复本机草稿")
        for key, value in {"instruction": "导航到办公区门口", "nav_start": "1", "nav_stop": "30",
                           "object_category_choice": "other", "object_category": "自定义取餐台", "room_type": "office",
                           "quality_notes": "待确认边界；不是审核通过"}.items():
            expect(self.page.locator(f'[data-key="{key}"]')).to_have_value(value)
        expect(self.page.locator('[data-key="narrow_passage"]')).to_be_checked()
        self.assertEqual([], self.mutations)
        self.assertEqual([], self.document["segments"])
        self.assertEqual("draft", self.document["status"])

    def test_draft_recovers_after_tab_close_and_record_switch(self):
        self.fill_valid_unsaved_pointnav()
        self.page.goto("http://qc.test/?session=demo2")
        expect(self.page.locator("#qc-add-segment")).to_be_enabled()
        expect(self.page.locator('.qc-segment')).to_have_count(0)
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="instruction"]').fill("独立的第二条记录")
        self.page.close()
        self.page = self.context.new_page()
        self.page.route("http://qc.test/**", self.route)
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.goto("http://qc.test/?session=demo")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")
        self.page.goto("http://qc.test/?session=demo2")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("独立的第二条记录")
        self.assertEqual([], self.mutations)

    def test_refresh_qc_preserves_draft_and_conflicts_still_reject(self):
        self.fill_valid_unsaved_pointnav()
        self.version = 3
        self.document = {"status": "draft", "segments": [{"id": "other", "instruction": "同事的数据", "task_type": "PointNav"}]}
        self.page.locator("#qc-reload").click()
        expect(self.page.locator("#qc-shared-notice")).to_contain_text("服务器 v3，草稿基于 v1")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Version conflict")
        self.assertEqual(self.mutations[-1][1]["expected_version"], 1)
        self.reload_draft()
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")
        self.assertEqual(self.document["segments"][0]["instruction"], "同事的数据")

    def test_report_revision_is_not_silently_rebased_on_restore(self):
        self.fill_valid_unsaved_pointnav()
        self.report["report_revision"] = "report-new"
        self.reload_draft()
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Version conflict")
        self.assertEqual(self.mutations[-1][1]["report_revision"], "report-v1")
        self.assertEqual(self.document["status"], "draft")

    def test_successful_save_clears_only_own_draft_lineage(self):
        self.fill_valid_unsaved_pointnav()
        self.reload_draft()
        self.page.locator('[data-key="instruction"]').fill("刷新后继续填写")
        self.assertEqual(2, len(self.stored_drafts()))
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存 · v2")
        self.assertEqual([], self.stored_drafts())
        self.reload_draft()
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("刷新后继续填写")
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("版本 v2")
        self.assertFalse(self.page.evaluate("VLNQC.isDirty()"))

    def test_successful_complete_clears_draft_without_reverting_approval(self):
        self.fill_valid_unsaved_pointnav()
        self.reload_draft()
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        self.assertEqual([], self.stored_drafts())
        self.reload_draft()
        self.assertFalse(self.page.evaluate("VLNQC.isDirty()"))
        expect(self.page.locator("#qc-report")).to_contain_text("人工复核已确认")

    def test_reviewer_drafts_are_isolated_and_unassigned_work_is_retained(self):
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="instruction"]').fill("未选姓名时写的内容")
        self.page.locator("#qc-team-operator").select_option("morris")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("未选姓名时写的内容")
        self.assertTrue(all(value["reviewer_id"] == "morris" for value in self.stored_drafts()))
        self.page.locator("#qc-team-operator").select_option("flash")
        expect(self.page.locator('.qc-segment')).to_have_count(0)
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="instruction"]').fill("flash 的内容")
        self.page.locator("#qc-team-operator").select_option("morris")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("未选姓名时写的内容")
        self.reload_draft()
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("未选姓名时写的内容")
        self.assertEqual([], self.mutations)

    def test_local_storage_failure_warns_and_keeps_edits(self):
        self.page.evaluate("() => { Storage.prototype.setItem = function() { throw new DOMException('full', 'QuotaExceededError'); }; }")
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="instruction"]').fill("不能丢掉这个")
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("本机保存失败")
        self.page.locator("#qc-reload").click()
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("不能丢掉这个")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        self.assertEqual(self.document["segments"][0]["instruction"], "不能丢掉这个")

    def test_multiple_tabs_keep_independent_drafts_and_save_does_not_erase_other(self):
        self.fill_valid_unsaved_pointnav()
        other = self.context.new_page()
        other.route("http://qc.test/**", self.route)
        other.on("pageerror", lambda error: self.errors.append(str(error)))
        other.goto("http://qc.test/?session=demo")
        expect(other.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")
        other.locator('[data-key="instruction"]').fill("标签页二的内容")
        self.page.locator('[data-key="instruction"]').fill("标签页一继续填写")
        self.assertEqual({value["document"]["segments"][0]["instruction"] for value in self.stored_drafts()}, {"标签页二的内容", "标签页一继续填写"})
        other.locator("#qc-save").click()
        expect(other.locator("#qc-doc-meta")).to_contain_text("已保存 · v2")
        self.assertEqual([value["document"]["segments"][0]["instruction"] for value in self.stored_drafts()], ["标签页一继续填写"])
        self.reload_draft()
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("标签页一继续填写")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Version conflict")

    def test_add_delete_and_cursor_survive_immediate_refresh(self):
        self.page.locator("#qc-add-segment").click()
        self.reload_draft()
        expect(self.page.locator('.qc-segment')).to_have_count(1)
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="instruction"]').nth(1).fill("保留第二段")
        self.page.locator('.qc-remove').nth(0).click()
        self.page.locator("#jump-time").evaluate("element => { element.value = '12.345'; }")
        self.page.locator('.qc-marker').filter(has=self.page.locator('[data-key="nav_start"]')).get_by_role("button").click()
        self.reload_draft()
        expect(self.page.locator('.qc-segment')).to_have_count(1)
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("保留第二段")
        expect(self.page.locator('[data-key="nav_start"]')).to_have_value("12.345")
        self.page.locator('.qc-remove').click()
        self.reload_draft()
        expect(self.page.locator('.qc-segment')).to_have_count(0)

    def test_discard_is_explicit_and_does_not_touch_server(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator("#qc-local-drafts > summary").click()
        self.page.once("dialog", lambda dialog: dialog.dismiss())
        self.page.locator("#qc-discard-draft").click()
        expect(self.page.locator('.qc-segment')).to_have_count(1)
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.page.locator("#qc-discard-draft").click()
        expect(self.page.locator('.qc-segment')).to_have_count(0)
        self.assertEqual([], self.stored_drafts())
        self.assertEqual([], self.mutations)

    def test_storage_failure_after_existing_backup_preserves_newer_memory(self):
        self.fill_valid_unsaved_pointnav()
        self.page.evaluate("() => { Storage.prototype.setItem = function() { throw new DOMException('full', 'QuotaExceededError'); }; }")
        self.page.locator('[data-key="instruction"]').fill("比磁盘备份更新的修改")
        self.page.locator("#qc-reload").click()
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("比磁盘备份更新的修改")
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("本机保存失败")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存 · v2")
        self.assertEqual([], self.stored_drafts())

    def test_invalid_local_json_does_not_block_server_loading(self):
        self.page.evaluate("() => localStorage.setItem('vln.qc.draft.v1:demo::bad', '{broken')")
        self.reload_draft()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("版本 v1")
        expect(self.page.locator('.qc-segment')).to_have_count(0)
        self.assertEqual([], self.mutations)

    def test_backup_download_contains_unsent_document_without_network_write(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator("#qc-local-drafts > summary").click()
        with self.page.expect_download() as download:
            self.page.locator("#qc-export-draft").click()
        data = json.loads(Path(download.value.path()).read_text(encoding="utf-8"))
        self.assertEqual(data["document"]["segments"][0]["instruction"], "导航到办公区门口")
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["reviewer_id"], "morris")
        self.assertEqual([], self.mutations)

    def test_remote_poll_preserves_draft_and_conflict(self):
        self.page.locator("#qc-add-segment").click()
        field = self.page.locator('[data-key="instruction"]')
        field.fill("My unsaved instruction")
        self.assignments[0]["document_version"] = 2
        self.page.evaluate("window.VLNQCCollaboration.refresh()")
        expect(self.page.locator("#qc-shared-notice")).to_contain_text("服务器 v2")
        expect(field).to_have_value("My unsaved instruction")
        self.conflict = True
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("本地修改保留")
        expect(field).to_have_value("My unsaved instruction")
        self.assertTrue(self.page.evaluate("window.VLNQC.isDirty()"))

    def test_scan_runs_asynchronously_without_false_pass(self):
        self.page.locator("#qc-scan-full").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("检查已排队")
        expect(self.page.locator("#qc-scan-full")).to_be_disabled()
        expect(self.page.locator("#qc-add-segment")).to_be_enabled()
        self.job["status"] = "completed"
        expect(self.page.locator("#qc-gate")).to_contain_text("待人工核验", timeout=10000)
        expect(self.page.locator("#qc-scan-full")).to_be_enabled()

    def test_own_scan_updates_draft_report_revision_without_document_rebase(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator("#qc-scan-full").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("检查已排队")
        self.report.update(report_revision="my-full-scan", scan_job_id="job-1")
        self.job.update(status="succeeded", report_revision="my-full-scan")
        expect(self.page.locator("#qc-scan-full")).to_be_enabled(timeout=10000)
        self.assertEqual(self.stored_drafts()[-1]["report_revision"], "my-full-scan")
        self.assertEqual(self.stored_drafts()[-1]["version"], 1)
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        self.assertEqual(self.mutations[-1][1]["report_revision"], "my-full-scan")
        self.assertEqual(self.mutations[-1][1]["expected_version"], 1)

    def test_own_scan_does_not_rebase_colleague_report_or_document_changes(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator("#qc-scan-full").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("检查已排队")
        # The scan's report was already modified by a colleague before polling.
        self.report.update(report_revision="colleague-revision", scan_job_id="job-1")
        self.job.update(status="succeeded", report_revision="my-full-scan")
        expect(self.page.locator("#qc-scan-full")).to_be_enabled(timeout=10000)
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Version conflict")
        self.assertEqual(self.mutations[-1][1]["report_revision"], "report-v1")
        self.assertEqual(self.mutations[-1][1]["expected_version"], 1)
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")
        self.assertTrue(self.stored_drafts())

    def test_own_scan_never_advances_colleague_document_version(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator("#qc-scan-full").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("检查已排队")
        self.report.update(report_revision="my-full-scan", scan_job_id="job-1")
        self.job.update(status="succeeded", report_revision="my-full-scan")
        self.version = 2
        expect(self.page.locator("#qc-scan-full")).to_be_enabled(timeout=10000)
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Version conflict")
        self.assertEqual(self.mutations[-1][1]["report_revision"], "my-full-scan")
        self.assertEqual(self.mutations[-1][1]["expected_version"], 1)
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")

    def test_another_scan_job_does_not_rebase_draft_report(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator("#qc-scan-full").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("检查已排队")
        self.report.update(report_revision="another-scan", scan_job_id="job-2")
        self.job.update(id="job-2", status="succeeded", report_revision="another-scan")
        expect(self.page.locator("#qc-scan-full")).to_be_enabled(timeout=10000)
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Version conflict")
        self.assertEqual(self.mutations[-1][1]["report_revision"], "report-v1")

    def test_workflow_offline_does_not_remove_existing_work(self):
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="instruction"]').fill("Preserve me")
        self.workflow_available = False
        self.page.evaluate("window.VLNQCCollaboration.refresh()")
        expect(self.page.locator("#qc-team-message")).to_contain_text("共享任务暂不可用")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("Preserve me")
        expect(self.page.locator("#qc-team-rows tr")).to_have_count(3)

    def test_automatic_scan_follows_exact_report_without_document_rebase(self):
        self.fill_valid_unsaved_pointnav()
        self.job = {"id": "auto-1", "status": "succeeded", "automatic": True,
                    "trigger": "automatic", "previous_report_revision": "report-v1",
                    "running_report_revision": "running-auto-1", "report_revision": "auto-result"}
        self.report.update(report_revision="auto-result", scan_job_id="auto-1")
        expect(self.page.locator("#qc-auto-scan-state")).to_contain_text("全量检查已完成", timeout=10000)
        self.page.wait_for_function("() => Object.keys(localStorage).filter(k => k.startsWith('vln.qc.draft.v1:')).some(k => JSON.parse(localStorage[k]).report_revision === 'auto-result')")
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        self.assertEqual(self.mutations[-1][1]["expected_version"], 1)
        self.assertEqual(self.mutations[-1][1]["report_revision"], "auto-result")
        self.assertFalse(any(path.endswith('/qc/scan') for path, _ in self.mutations))

    def test_automatic_scan_does_not_adopt_colleague_review(self):
        self.fill_valid_unsaved_pointnav()
        self.job = {"id": "auto-2", "status": "succeeded", "automatic": True,
                    "trigger": "automatic", "previous_report_revision": "report-v1",
                    "running_report_revision": "running-auto-2", "report_revision": "auto-result"}
        self.report.update(report_revision="colleague-review", scan_job_id="auto-2", reviewed_by="other")
        self.page.wait_for_timeout(5500)
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Version conflict")
        self.assertEqual(self.mutations[-1][1]["report_revision"], "report-v1")

    def test_scan_failure_visible_even_when_manual_review_completed(self):
        self.assignments[0].update(qc_status="error", scan_status="failed", qc_completed=True)
        self.page.evaluate("window.VLNQCCollaboration.refresh()")
        row = self.page.locator('tr[data-session-id="demo"]')
        expect(row).to_contain_text("质检完成")
        expect(row.locator('.qc-auto-check-failure')).to_contain_text("自动检查异常")

    def test_real_workflow_schema_and_person_target(self):
        self.assignments[:] = [
            {"session_id": "demo", "member_id": "morris", "duration_s": 360,
             "qc_status": "pass", "annotation_status": "approved", "annotation_version": 3,
             "conversion": {"status": "succeeded", "output": {"path": "/cpfs/episodes/demo", "segment_count": 2}}},
            {"session_id": "demo2", "member_id": "flash", "duration_s": 60,
             "qc_status": "not_scanned", "annotation_status": "draft", "annotation_version": 0,
             "conversion": {"status": "blocked", "reason": "waiting for approved full QC", "job_id": None}},
        ]
        self.page.evaluate("window.VLNQCCollaboration.refresh()")
        expect(self.page.locator("#qc-team-rows tr")).to_have_count(2)
        expect(self.page.locator("#qc-team-rows")).to_contain_text("/cpfs/episodes/demo")
        expect(self.page.locator("#qc-team-rows")).not_to_contain_text("[object Object]")
        expect(self.page.locator("#qc-team-rows")).to_contain_text("质检完成")
        expect(self.page.locator("#qc-team-rows")).to_contain_text("waiting for approved full QC")
        self.page.locator("#qc-team-status").select_option("pending")
        expect(self.page.locator("#qc-team-rows tr")).to_have_count(1)
        expect(self.page.locator("#qc-team-rows")).to_contain_text("demo2")
        self.document["segments"] = [{"id": "legacy-person", "task_type": "PersonFollowing", "manu_start": 12, "manu_stop": 0}]
        self.page.locator("#qc-reload").click()
        self.page.locator(".qc-supplementary-details > summary").click()
        expect(self.page.locator('[data-key="task_type"]')).to_have_value("PersonFollowing")
        self.page.locator('[data-key="person_target_id"]').fill("person-01")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        self.assertEqual("person-01", self.document["segments"][0]["person_target_id"])

    def test_dataset_paths_take_precedence_and_original_title_is_searchable(self):
        self.assignments[0].update(
            title="20261007_ObjectNav_demo", original_title="从零食架拿零食到7F-268",
            conversion={"status": "succeeded", "output": {
                "path": "/cpfs/episodes/_internal/jobs/abc123",
                "datasets": [
                    {"task_type": "ObjectNav", "path": "/cpfs/episodes/ObjectNav/vln_20261007_demo"},
                    {"task_type": "PointNav", "path": "/cpfs/episodes/PointNav/vln_20261007_demo"},
                ]}})
        self.page.evaluate("window.VLNQCCollaboration.refresh()")
        rows = self.page.locator("#qc-team-rows")
        expect(rows).to_contain_text("/cpfs/episodes/ObjectNav/vln_20261007_demo")
        expect(rows).to_contain_text("/cpfs/episodes/PointNav/vln_20261007_demo")
        expect(rows).to_contain_text("ObjectNav 数据集")
        expect(rows).to_contain_text("PointNav 数据集")
        expect(rows).not_to_contain_text("_internal/jobs/abc123")
        # Old output formats continue to expose their usable output path.
        expect(rows).to_contain_text("/cpfs/episodes/demo2")
        self.page.locator("#qc-team-query").fill("零食架")
        expect(rows.locator("tr")).to_have_count(1)
        expect(rows).to_contain_text("20261007_ObjectNav_demo")
        expect(self.page.locator("#qc-team-message")).to_contain_text("1 / 3")
        self.page.locator("#qc-team-query").fill("20261007_objectnav")
        expect(rows.locator("tr")).to_have_count(1)
        expect(rows).to_contain_text("20261007_ObjectNav_demo")

    def test_compact_layout_preserves_optional_tools(self):
        expect(self.page.locator(".sidebar > #qc-team-board")).to_have_count(1)
        expect(self.page.locator(".platform-banner")).to_have_count(0)
        expect(self.page.locator(".header-tools [data-replay-link]")).to_have_count(1)
        expect(self.page.locator("#qc-scan-full")).to_be_visible()
        expect(self.page.locator("#qc-scan-sample")).not_to_be_visible()
        expect(self.page.locator("#annotation-instruction")).not_to_be_visible()
        expect(self.page.locator("#qc-publish")).not_to_be_visible()
        expect(self.page.locator("#qc-team-members")).not_to_be_visible()
        self.page.locator(".qc-document-details > summary").click()
        expect(self.page.locator("#qc-author")).to_be_visible()
        expect(self.page.locator("#qc-status")).to_have_count(1)
        expect(self.page.locator("#qc-status")).not_to_be_visible()
        self.page.locator(".qc-document-details > summary").click()
        order = self.page.evaluate("""() => [...document.querySelector('.qc-review-layout').children]
            .map(n => n.id || n.className)""")
        self.assertLess(order.index("qc-preview"), order.index("qc-review-scroll"))
        expect(self.page.locator('#qc-review-scroll > #qc-workbench')).to_have_count(1)
        self.page.locator(".qc-optional-instruction > summary").click()
        expect(self.page.locator("#annotation-instruction")).to_be_visible()
        summary = self.page.locator(".qc-topics-disclosure > summary")
        summary.focus()
        self.page.keyboard.press("Space")
        self.assertTrue(self.page.locator(".qc-topics-disclosure").evaluate("e => e.open"))
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 390)

    def test_task_fields_are_conditional_without_losing_values(self):
        self.document["segments"] = [{"id": "legacy-person", "task_type": "PersonFollowing", "manu_start": 12, "manu_stop": 0}]
        self.page.locator("#qc-reload").click()
        self.page.locator(".qc-supplementary-details > summary").click()
        task = self.page.locator('[data-key="task_type"]')
        expect(task).to_have_value("PersonFollowing")
        task.select_option("ObjectNav")
        category = self.page.locator('[data-key="object_category"]')
        person = self.page.locator('[data-key="person_target_id"]')
        picker = self.page.locator('[data-key="object_category_choice"]')
        expect(picker).to_be_visible()
        expect(category).not_to_be_visible()
        picker.select_option("other")
        expect(category).to_be_visible()
        expect(person).not_to_be_visible()
        category.fill("chair")
        task.select_option("PersonFollowing")
        expect(category).not_to_be_visible()
        expect(person).to_be_visible()
        person.fill("person-01")
        task.select_option("PointNav")
        expect(category).not_to_be_visible()
        expect(person).not_to_be_visible()
        expect(self.page.locator('[data-key="quality"]')).to_have_value("pending")
        expect(self.page.locator('[data-key="manu_start"]')).to_have_count(0)
        expect(self.page.locator('[data-key="manu_stop"]')).to_have_count(0)
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        segment = self.document["segments"][0]
        self.assertEqual("chair", segment["object_category"])
        self.assertEqual("person-01", segment["person_target_id"])
        self.assertEqual(12, segment["manu_start"])
        self.assertEqual(0, segment["manu_stop"])
        self.assertEqual("pending", segment["quality"])

    def test_new_segments_only_offer_pointnav_and_objectnav(self):
        self.page.locator("#qc-add-segment").click()
        task = self.page.locator('[data-key="task_type"]')
        expect(task.locator("option")).to_have_count(2)
        self.assertEqual(task.locator("option").evaluate_all("items => items.map(item => item.value)"),
                         ["ObjectNav", "PointNav"])
        task.select_option("PointNav")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        self.assertEqual(self.document["segments"][0]["task_type"], "PointNav")

    def fill_valid_unsaved_pointnav(self):
        self.page.locator("#qc-team-operator").select_option("morris")
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="task_type"]').select_option("PointNav")
        self.page.locator('[data-key="instruction"]').fill("导航到办公区门口")
        self.page.locator('[data-key="nav_start"]').fill("1")
        self.page.locator('[data-key="nav_stop"]').fill("30")
        self.page.locator(".qc-supplementary-details > summary").click()

    def test_complete_submits_unsaved_document_and_report_once(self):
        self.fill_valid_unsaved_pointnav()
        expect(self.page.locator("#qc-approve")).to_have_text("确认人工复核并转换")
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("v2")
        expect(self.page.locator('.qc-team-table tr[data-session-id="demo"]')).to_contain_text("20261007_PointNav_reviewed")
        expect(self.page.locator("#session-title")).to_have_text("20261007_PointNav_reviewed")
        self.assertEqual(len(self.mutations), 1)
        path, payload = self.mutations[0]
        self.assertEqual(path, "/api/timeline/demo/qc/complete")
        self.assertEqual(payload["expected_version"], 1)
        self.assertEqual(payload["report_revision"], "report-v1")
        self.assertEqual(payload["reviewer"], "Morris")
        self.assertTrue(payload["confirm"])
        self.assertEqual(payload["document"]["segments"][0]["nav_stop"], 30)
        self.assertEqual(self.document["status"], "approved")
        self.assertEqual(self.report["review_policy"], "human-confirm-v2")
        self.assertEqual(self.report["overall_status"], "pass")
        self.assertFalse(self.page.evaluate("window.VLNQC.isDirty()"))
        expect(self.page.locator("#qc-report")).to_contain_text("人工复核已确认，转换进度见左侧")
        expect(self.page.locator("#qc-report")).not_to_contain_text("需要人工复核")
        expect(self.page.locator("#qc-report .qc-manual")).to_have_count(0)
        expect(self.page.get_by_role("button", name="去填写任务并统一确认")).to_have_count(0)

    def test_objectnav_separate_operation_instruction_survives_draft_reload_and_save(self):
        self.fill_valid_unsaved_pointnav()
        operation = self.page.locator('[data-key="manipulation_instruction"]')
        expect(operation).not_to_be_visible()
        self.page.locator('[data-key="task_type"]').select_option("ObjectNav")
        expect(operation).to_be_visible()
        self.page.locator('[data-key="object_category_choice"]').select_option("135")
        self.page.locator('[data-key="instruction"]').fill("导航到零食架前")
        operation.fill("从零食架拿一包饼干放入篮子")
        self.reload_draft()
        expect(operation).to_have_value("从零食架拿一包饼干放入篮子")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到零食架前")
        expect(self.page.locator('[data-key="object_category_choice"]')).to_have_value("135")
        self.page.locator('[data-key="task_type"]').select_option("PointNav")
        expect(operation).not_to_be_visible()
        self.page.locator('[data-key="task_type"]').select_option("ObjectNav")
        expect(operation).to_have_value("从零食架拿一包饼干放入篮子")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        segment = self.document["segments"][0]
        self.assertEqual(segment["instruction"], "导航到零食架前")
        self.assertEqual(segment["manipulation_instruction"], "从零食架拿一包饼干放入篮子")
        self.assertEqual(segment["category"], "SnackRack")
        self.assertEqual(segment["category_id"], 135)

    def test_unified_objectnav_completion_keeps_navigation_and_operation_separate(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator('[data-key="task_type"]').select_option("ObjectNav")
        self.page.locator('[data-key="object_category_choice"]').select_option("135")
        self.page.locator('[data-key="instruction"]').fill("导航到零食架前")
        self.page.locator('[data-key="manipulation_instruction"]').fill("拿一包饼干")
        self.page.locator('[data-key="stop_object_visible"]').check()
        self.page.locator('[data-key="stop_reachable"]').check()
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        self.assertEqual(len(self.mutations), 1)
        self.assertEqual(self.mutations[0][0], "/api/timeline/demo/qc/complete")
        segment = self.mutations[0][1]["document"]["segments"][0]
        self.assertEqual(segment["instruction"], "导航到零食架前")
        self.assertEqual(segment["manipulation_instruction"], "拿一包饼干")
        self.assertEqual(segment["category_id"], 135)

    def test_reviewed_report_with_draft_still_requires_unified_submission(self):
        self.report.update(overall_status="pass", manual_checks=[{"label": "Check trajectory", "status": "pass"}])
        self.page.locator("#qc-reload").click()
        expect(self.page.locator("#qc-report")).to_contain_text("报告已复核，还需完成任务标注并统一提交")
        expect(self.page.locator("#qc-report")).not_to_contain_text("人工复核已确认，转换进度见左侧")
        expect(self.page.get_by_role("button", name="去填写任务并统一确认")).to_be_visible()
        self.report.update(overall_status="fail", checks=[{"label": "Image", "status": "fail", "message": "缺少图像"}])
        self.page.locator("#qc-reload").click()
        expect(self.page.locator("#qc-report")).to_contain_text("缺少图像")
        expect(self.page.locator("#qc-report")).to_contain_text("未通过")
        expect(self.page.locator("#qc-report")).not_to_contain_text("人工复核已确认，转换进度见左侧")

    def test_complete_failure_and_conflict_keep_local_edits_without_partial_approval(self):
        self.fill_valid_unsaved_pointnav()
        original_report = json.loads(json.dumps(self.report))
        original_document = json.loads(json.dumps(self.document))
        self.complete_error = "source fingerprint changed"
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("source fingerprint changed")
        self.assertEqual(self.document, original_document)
        self.assertEqual(self.report, original_report)
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")
        self.assertTrue(self.page.evaluate("window.VLNQC.isDirty()"))
        self.complete_error = None
        self.conflict = True
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Version conflict")
        self.assertEqual(self.document, original_document)
        self.assertEqual(self.report, original_report)
        self.assertEqual([path for path, _ in self.mutations], ["/api/timeline/demo/qc/complete"] * 2)
        expect(self.page.locator('[data-key="nav_stop"]')).to_have_value("30")
        self.conflict = False
        self.report["report_revision"] = "changed-on-server"
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Version conflict")
        self.assertEqual(self.document, original_document)
        self.assertEqual(self.report["overall_status"], "needs_review")
        self.assertEqual(self.mutations[-1][1]["report_revision"], "report-v1")

    def test_complete_requires_segments_and_valid_navigation_only(self):
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("至少一个实际导航任务段")
        self.fill_valid_unsaved_pointnav()
        self.page.locator('[data-key="nav_stop"]').fill("")
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("Nav_Start / Nav_Stop")
        for invalid in ("0", "1", "361"):
            self.page.locator('[data-key="nav_stop"]').fill(invalid)
            self.page.locator("#qc-approve").click()
            expect(self.page.locator("#qc-gate")).to_contain_text("Nav_Start / Nav_Stop")
        self.assertEqual([], self.mutations)
        self.page.locator('[data-key="nav_stop"]').fill("30")
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        segment = self.mutations[0][1]["document"]["segments"][0]
        self.assertEqual(segment["quality"], "pending")
        for key in ("collision", "stalled", "non_optimal_path", "stop_object_visible", "stop_reachable"):
            self.assertIsNone(segment[key])

    def test_supplementary_fields_collapsed_and_not_required(self):
        self.page.locator("#qc-add-segment").click()
        expect(self.page.locator('.qc-supplementary-details > summary')).to_have_text("补充信息（选填，不影响提交）")
        for key in ("quality", "room_type", "dynamic_obstacle_count", "collision", "stop_reachable"):
            expect(self.page.locator(f'[data-key="{key}"]')).not_to_be_visible()
        for key in ("manu_start", "manu_stop"):
            expect(self.page.locator(f'[data-key="{key}"]')).to_have_count(0)

    def test_incomplete_scan_and_corrupt_source_still_block_confirmation(self):
        self.fill_valid_unsaved_pointnav()
        self.report["mode"] = "sampled"
        self.page.locator("#qc-reload").click()
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("后台正在安排全量检查")
        self.report.update(mode="full", overall_status="running")
        self.page.locator("#qc-reload").click()
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("全量检查仍在运行")
        self.report.update(overall_status="fail", checks=[{"name": "mcap_boundary", "status": "fail", "message": "MCAP footer missing"}])
        self.page.locator("#qc-reload").click()
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("MCAP footer missing")
        self.assertEqual([], self.mutations)
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到办公区门口")

    def test_complete_preserves_quality_flags_and_legacy_manipulation_times(self):
        self.document.update(operator="Morris", segments=[{
            "id": "historical", "task_type": "PointNav", "instruction": "保留原任务", "nav_start": 10, "nav_stop": 20,
            "manu_start": 0, "manu_stop": 5, "markers": {"Nav_Start": 10, "Nav_Stop": 20, "Manu_Start": 0, "Manu_Stop": 5},
            "quality": "flawed", "collision": True, "stalled": True, "non_optimal_path": True,
            "review": {"collision": True, "pause": True, "path_optimal": False}, "quality_notes": "保留已有瑕疵记录",
        }])
        self.report.update(overall_status="fail", checks=[{"id": "image_resolution", "status": "fail", "message": "尺寸未达到建议值"}])
        self.page.locator("#qc-reload").click()
        self.page.locator('[data-key="nav_stop"]').fill("22")
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        value = self.mutations[0][1]["document"]["segments"][0]
        self.assertEqual(value["quality"], "flawed")
        self.assertTrue(value["collision"])
        self.assertTrue(value["stalled"])
        self.assertTrue(value["non_optimal_path"])
        self.assertEqual(value["review"], {"collision": True, "pause": True, "path_optimal": False})
        self.assertEqual(value["manu_start"], 0)
        self.assertEqual(value["manu_stop"], 5)
        self.assertEqual(value["markers"], {"Nav_Start": 10, "Nav_Stop": 22, "Manu_Start": 0, "Manu_Stop": 5})
        self.assertEqual(value["quality_notes"], "保留已有瑕疵记录")
        expect(self.page.locator("#qc-report")).to_contain_text("人工复核已确认")
        expect(self.page.locator("#qc-report")).to_contain_text("尺寸未达到建议值")

    def test_overlapping_independent_tasks_do_not_block_confirmation(self):
        self.document.update(operator="Morris", segments=[
            {"id": "later", "task_type": "PointNav", "instruction": "任务甲", "nav_start": 10, "nav_stop": 30},
            {"id": "earlier", "task_type": "ObjectNav", "instruction": "任务乙", "nav_start": 1, "nav_stop": 15, "object_category_id": 136},
        ])
        self.page.locator("#qc-reload").click()
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        self.assertEqual(len(self.mutations[0][1]["document"]["segments"]), 2)

    def test_conversion_failure_does_not_undo_completed_qc(self):
        self.fill_valid_unsaved_pointnav()
        self.complete_conversion_status = "failed"
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成；转换尚未成功")
        row = self.page.locator('.qc-team-table tr[data-session-id="demo"]')
        expect(row.locator(".qc-team-qc")).to_have_text("质检完成")
        expect(row.locator(".qc-team-output")).to_contain_text("转换失败")
        self.assertEqual(len(self.mutations), 1)

    def test_authoritative_completion_false_and_distinct_pending_labels(self):
        self.assignments[:] = [
            {"session_id": "demo", "qc_completed": False, "qualified": True,
             "document_status": "approved", "report_status": "pass", "segment_count": 1},
            {"session_id": "empty", "qc_completed": False, "document_version": 2,
             "report_status": "needs_review", "segment_count": 0},
            {"session_id": "scan", "qc_completed": False, "report_status": "running", "segment_count": 0},
            {"session_id": "completed", "qc_completed": True, "conversion": {"status": "failed"}},
        ]
        self.page.evaluate("window.VLNQCCollaboration.refresh()")
        rows = self.page.locator("#qc-team-rows")
        expect(rows.locator('[data-session-id="demo"] .qc-team-qc')).to_have_text("待人工确认")
        expect(rows.locator('[data-session-id="empty"] .qc-team-qc')).to_have_text("待标注")
        expect(rows.locator('[data-session-id="scan"] .qc-team-qc')).to_have_text("检查中")
        expect(rows.locator('[data-session-id="completed"] .qc-team-qc')).to_have_text("质检完成")

    def test_legacy_task_types_remain_drafts_without_silent_remapping(self):
        for task_type in ("PersonFollowing", "InstructionFollow"):
            with self.subTest(task_type=task_type):
                self.document["segments"] = [{"id": "legacy", "task_type": task_type,
                                               "instruction": "保留历史指令", "person_target_id": "person-01"}]
                self.page.locator("#qc-reload").click()
                task = self.page.locator('[data-key="task_type"]')
                expect(task).to_have_value(task_type)
                expect(task.locator("option")).to_have_count(3)
                expect(task.locator(f'option[value="{task_type}"]')).to_contain_text("历史类型（当前不支持）")
                before = len(self.mutations)
                self.page.locator("#qc-approve").click()
                expect(self.page.locator("#qc-gate")).to_contain_text("当前仅支持 PointNav")
                self.assertEqual(len(self.mutations), before)
                self.page.locator("#qc-save").click()
                expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
                value = self.document["segments"][0]
                self.assertEqual(value["task_type"], task_type)
                self.assertEqual(value["instruction"], "保留历史指令")
                self.assertEqual(value["person_target_id"], "person-01")
                self.assertEqual(value["status"], "draft")
                self.page.locator("#qc-reload").click()
                expect(task).to_have_value(task_type)

    def test_objectnav_taxonomy_selection_and_other_roundtrip(self):
        self.page.locator("#qc-add-segment").click()
        picker = self.page.locator('[data-key="object_category_choice"]')
        custom = self.page.locator('[data-key="object_category"]')
        expect(picker.locator("option")).to_have_count(139)
        expect(picker.locator('option[value="0"]')).to_contain_text("Unknown")
        expect(picker.locator('option[value="131"]')).to_contain_text("Airpurifier")
        expect(picker.locator('option[value="134"]')).to_have_text("134 · ChargingPile · 充电桩")
        expect(picker.locator('option[value="135"]')).to_have_text("135 · SnackRack · 零食架")
        expect(picker.locator('option[value="136"]')).to_have_text("136 · Trash · 垃圾")
        expect(picker).to_have_value("")
        expect(custom).not_to_be_visible()
        picker.select_option("7")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        value = self.document["segments"][0]
        self.assertEqual(value["category_id"], 7)
        self.assertEqual(value["object_category_id"], 7)
        self.assertEqual(value["category"], "Chair")
        self.assertEqual(value["category_zh"], "椅子")
        self.assertFalse(value["category_is_custom"])
        self.page.locator("#qc-reload").click()
        expect(picker).to_have_value("7")
        picker.select_option("other")
        expect(custom).to_be_visible()
        custom.fill("紫色多边形展台")
        picker.select_option("67")
        expect(custom).not_to_be_visible()
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("v3")
        self.page.locator("#qc-reload").click()
        expect(picker).to_have_value("67")
        picker.select_option("other")
        expect(custom).to_have_value("紫色多边形展台")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("v4")
        value = self.document["segments"][0]
        self.assertIsNone(value["category_id"])
        self.assertEqual(value["category"], "紫色多边形展台")
        self.assertTrue(value["category_is_custom"])

    def test_objectnav_only_needs_category_not_visibility_flags(self):
        self.fill_valid_unsaved_pointnav()
        self.page.locator('[data-key="task_type"]').select_option("ObjectNav")
        self.page.locator('[data-key="object_category_choice"]').select_option("other")
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("需要一个目标类别")
        self.assertEqual([], self.mutations)
        self.page.locator('[data-key="object_category"]').fill("自定义目标")
        self.page.locator("#qc-approve").click()
        expect(self.page.locator("#qc-gate")).to_contain_text("质检完成")
        self.assertEqual(self.document["status"], "approved")
        self.assertEqual(self.document["segments"][0]["category"], "自定义目标")
        self.assertIsNone(self.document["segments"][0]["stop_object_visible"])
        self.assertIsNone(self.document["segments"][0]["stop_reachable"])

    def test_legacy_free_text_is_never_guessed_to_taxonomy(self):
        self.document["segments"] = [{"id": "legacy", "task_type": "ObjectNav", "object_category": "chair"}]
        self.page.locator("#qc-reload").click()
        picker = self.page.locator('[data-key="object_category_choice"]')
        custom = self.page.locator('[data-key="object_category"]')
        expect(picker).to_have_value("other")
        expect(custom).to_have_value("chair")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        self.assertEqual(self.document["segments"][0]["category"], "chair")
        self.assertIsNone(self.document["segments"][0]["category_id"])

    def test_unknown_zero_survives_and_does_not_default_new_segments(self):
        self.page.locator("#qc-add-segment").click()
        picker = self.page.locator('[data-key="object_category_choice"]')
        expect(picker).to_have_value("")
        picker.select_option("0")
        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存")
        self.assertEqual(self.document["segments"][0]["category_id"], 0)
        self.page.locator("#qc-reload").click()
        expect(picker).to_have_value("0")
        expect(picker.locator("..")).to_contain_text("不是“拿不准”的替代项")

    def test_office_and_corridor_can_be_selected_saved_and_reloaded(self):
        self.page.locator("#qc-add-segment").click()
        field = self.page.locator('[data-key="room_type"]')
        expect(field.locator('option[value="office"]')).to_have_text("办公区")
        expect(field.locator('option[value="corridor"]')).to_have_text("走廊")
        for value in ("office", "corridor"):
            with self.subTest(room_type=value):
                self.page.locator(".qc-supplementary-details > summary").click()
                field.select_option(value)
                version = self.version + 1
                self.page.locator("#qc-save").click()
                expect(self.page.locator("#qc-doc-meta")).to_contain_text(f"已保存 · v{version}")
                self.assertEqual(value, self.document["segments"][0]["room_type"])
                self.page.locator("#qc-reload").click()
                expect(field).to_have_value(value)
        expect(field.locator('option[value="living_room"]')).to_have_text("客厅")

    def test_report_details_fold_but_failures_remain_visible(self):
        self.report.update(checks=[
            {"label": "Checksum", "status": "pass", "message": "Intact"},
            {"label": "Clock", "status": "fail", "message": "Timestamp gap"},
        ], topic_stats={"topic": {"count": 50}}, source_fingerprint="example-hash")
        self.page.locator("#qc-reload").click()
        expect(self.page.locator("#qc-report")).to_contain_text("Timestamp gap")
        expect(self.page.locator(".qc-check-row").filter(has_text="Clock")).to_be_visible()
        expect(self.page.locator(".qc-check-row").filter(has_text="Checksum")).not_to_be_visible()
        expect(self.page.locator(".qc-json")).not_to_be_visible()
        expect(self.page.locator("#qc-reviewer")).to_have_count(0)
        expect(self.page.get_by_role("button", name="去填写任务并统一确认")).to_be_visible()

    def test_human_acceptance_summary_does_not_claim_automatic_checks_passed(self):
        self.report.update(overall_status="pass", review_policy="human-confirm-v2", reviewed_by="Morris", checks=[
            {"label": "文件完整", "name": "mcap_boundary", "status": "pass"},
            {"label": "图像尺寸", "name": "image_resolution", "status": "fail", "message": "尺寸未达到建议值"},
        ], manual_checks=[{"label": "Check trajectory", "status": "needs_review"}])
        self.page.locator("#qc-reload").click()
        expect(self.page.locator(".qc-report-summary strong")).to_have_text("人工已确认")
        expect(self.page.locator("#qc-gate")).to_have_text("人工复核已确认；自动检查结果保留如下")
        expect(self.page.locator("#qc-gate")).not_to_contain_text("自动检查：通过")
        expect(self.page.locator(".qc-check-row").filter(has_text="图像尺寸")).to_contain_text("失败")
        expect(self.page.locator("#qc-report")).to_contain_text("尺寸未达到建议值")
        self.assertEqual(self.report["manual_checks"][0]["status"], "needs_review")
        # Older reports keep their original summary semantics.
        self.report.pop("review_policy")
        self.page.locator("#qc-reload").click()
        expect(self.page.locator(".qc-report-summary strong")).to_have_text("通过")
        expect(self.page.locator("#qc-gate")).to_have_text("自动检查：通过")

    def test_review_disclaimers_are_presentation_only(self):
        original_header = "2026-10-09｜flash 委托的 AI 辅助质检（不是 flash 本人已观看全片的声明）"
        scope = "检查范围：抽检 20 帧，未覆盖全片。"
        finding = "发现：12.4 秒处图像模糊，待核验。"
        markup = '<img src=x onerror="window.qcInjected=true">'
        original_notes = "\n".join([original_header, scope, finding, markup])
        original_tags = {"reviewer": "AI-assisted for flash", "status": "待人工核验", "scope": "抽检20帧"}
        self.document.update(notes=original_notes, global_tags=original_tags.copy())
        self.report.update(
            overall_status="fail",
            flags=[
                "[AI辅助初筛]" + scope,
                {"message": "[AI辅助初筛]" + finding, "severity": "warning"},
                "[AI辅助初筛]" + markup,
            ],
            checks=[
                {"label": "时间戳", "status": "fail", "message": "时间戳存在缺口"},
                {"label": "碰撞检查", "status": "needs_review", "message": "需要复核轨迹"},
            ],
        )
        original_report = json.loads(json.dumps(self.report))
        self.page.locator("#qc-reload").click()

        notes = self.page.locator("#qc-review-notes")
        body = self.page.locator("#qc-review-notes-body")
        expect(notes).to_be_visible()
        expect(body).to_have_text("\n".join(["2026-10-09｜flash 质检记录", scope, finding, markup]))
        expect(notes).not_to_contain_text(original_header)
        expect(notes).not_to_contain_text("辅助复核记录，不代表质检通过")
        expect(notes.locator(".qc-hint")).to_have_count(0)
        expect(body).to_contain_text(scope)
        expect(body).to_contain_text(finding)
        flags = self.page.locator(".qc-flags")
        expect(flags.locator("li")).to_have_text([
            "[初筛] " + scope, "[初筛] " + finding, "[初筛] " + markup,
        ])
        expect(flags).not_to_contain_text("[AI辅助初筛]")
        expect(self.page.locator(".qc-report-summary")).to_contain_text("未通过")
        expect(self.page.locator(".qc-check-row").filter(has_text="时间戳")).to_contain_text("失败")
        expect(self.page.locator(".qc-check-row").filter(has_text="碰撞检查")).to_contain_text("待核验")
        expect(self.page.locator("#qc-review-notes img, .qc-flags img")).to_have_count(0)
        self.assertFalse(self.page.evaluate("Boolean(window.qcInjected)"))
        self.assertEqual(1, self.version)
        self.assertEqual([], self.mutations)

        self.page.locator("#qc-save").click()
        expect(self.page.locator("#qc-doc-meta")).to_contain_text("已保存 · v2")
        self.assertEqual(original_notes, self.document["notes"])
        self.assertEqual(original_tags, self.document["global_tags"])
        self.assertEqual("draft", self.document["status"])
        self.assertEqual(original_report, self.report)
        self.assertEqual(1, len(self.mutations))
        self.assertEqual("/api/timeline/demo/qc/document", self.mutations[0][0])
        self.assertEqual(1, self.mutations[0][1]["expected_version"])
        expect(body).to_have_text("\n".join(["2026-10-09｜flash 质检记录", scope, finding, markup]))
        expect(self.page.locator(".qc-report-summary")).to_contain_text("未通过")
        self.assertFalse(self.page.evaluate("Boolean(window.qcInjected)"))


if __name__ == "__main__":
    unittest.main()
