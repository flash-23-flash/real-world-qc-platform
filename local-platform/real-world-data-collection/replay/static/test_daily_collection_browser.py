"""Daily collection charts: isolated browser and date/count regressions.

All network requests are intercepted, so these tests never touch production
recordings, annotations, conversions, or robot control interfaces.

Run:
  .tmp/vln-replay-tools/Scripts/python.exe <this-file>
"""
import json
import os
from pathlib import Path
import unittest
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright


STATIC = Path(__file__).resolve().parent


class DailyCollectionBrowserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        executable = os.environ.get(
            "QC_TEST_BROWSER", r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        )
        options = {"headless": True}
        if Path(executable).is_file():
            options["executable_path"] = executable
        cls.browser = cls.playwright.chromium.launch(**options)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        # Intentionally not Asia/Shanghai: collection dates must not depend on
        # the reviewer laptop's configured timezone.
        self.context = self.browser.new_context(
            timezone_id="America/Los_Angeles", viewport={"width": 1440, "height": 1000}
        )
        self.context.add_init_script("""(() => {
            const OriginalDate = Date;
            const now = OriginalDate.parse('2026-10-13T01:00:00Z');
            window.Date = class extends OriginalDate {
                constructor(...args) { super(...(args.length ? args : [now])); }
                static now() { return now; }
            };
        })();""")
        self.page = self.context.new_page()
        self.page.set_default_timeout(5000)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.mutations = []
        self.sessions_error = False
        self.sessions_payload = None
        self.sessions = [
            self.row("demo", "2026-10-07T15:59:59Z", "EX001", 60),
            self.row("midnight", "2026-10-07T16:00:00Z", "EX002", 120),
            self.row("rec_20261009_093000_fallback", None, "EX001", None),
            self.row("today", "2026-10-13T00:01:00+08:00", "EX001", 30),
            self.row("unknown", None, "EX001", 10, title="20261007_PointNav_title_only"),
        ]
        self.page.route("http://daily.test/**", self.route)

    @staticmethod
    def row(id_, started_at, robot_id="EX001", duration_s=60, **extra):
        return {
            "id": id_, "started_at": started_at, "robot_id": robot_id,
            "duration_s": duration_s, "status": "not_indexed",
            "title": f"Recording {id_}", **extra,
        }

    def tearDown(self):
        try:
            self.assertEqual([], self.errors, "Unexpected JavaScript exception")
            self.assertEqual([], self.mutations, "Visualization must be read-only")
        finally:
            self.context.close()

    def route(self, route):
        path = urlparse(route.request.url).path
        if route.request.method not in {"GET", "HEAD"}:
            self.mutations.append((path, route.request.post_data))
            route.fulfill(status=405, json={"error": "Read-only test"})
            return
        code, body = 200, {}
        if path == "/api/timeline/sessions":
            if self.sessions_error:
                code, body = 503, {"error": "Temporary catalogue failure"}
            else:
                body = self.sessions_payload if self.sessions_payload is not None else {
                    "sessions": self.sessions, "storage_mode": "cpfs"
                }
        elif path == "/api/timeline/health":
            body = {"ok": True, "qc_enabled": True, "annotations_enabled": True}
        elif path == "/api/qc/workflow":
            body = {
                "members": [{"id": "flash", "name": "flash"}],
                "assignments": [{
                    "session_id": row["id"], "assignee": "flash",
                    "title": row["title"], "robot_id": row["robot_id"],
                    "duration_s": row["duration_s"], "document_status": "draft",
                    "document_version": 1, "report_status": "needs_review",
                    "conversion": {"status": "not_eligible"},
                } for row in self.sessions if row.get("id")],
            }
        elif path.endswith("/qc/document"):
            body = {"document": {"status": "draft", "operator": "flash", "segments": []},
                    "version": 1, "csrf_token": "test-token"}
        elif path.endswith("/qc/report"):
            body = {"report": {"overall_status": "needs_review", "mode": "full",
                    "manual_checks": [], "checks": [], "report_revision": "r1",
                    "duration_s": 360, "created_at": "2026-10-13T01:00:00Z"}}
        elif path.endswith("/qc/versions"):
            body = {"versions": []}
        elif path.startswith("/api/qc/scans/"):
            body = {"job": None, "report": None}
        elif path.endswith("/annotation"):
            body = {"csrf_token": "test-token", "annotation": {"instruction": "", "status": "draft"}, "version": 0}
        elif not path.startswith("/api/"):
            file = STATIC / path.lstrip("/")
            if file.is_file() and file.parent == STATIC:
                mime = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".json": "application/json"}.get(file.suffix, "text/plain")
                route.fulfill(status=200, content_type=f"{mime}; charset=utf-8", body=file.read_bytes())
                return
            code = 404
        route.fulfill(status=code, content_type="application/json", body=json.dumps(body))

    def open(self, entry="data.html"):
        self.page.goto(f"http://daily.test/{entry}?session=demo")
        expect(self.page.locator("#collection-stats")).to_have_count(1)
        self.page.wait_for_function("() => !!window.VLNCollectionStats")
        expect(self.page.locator("#collection-today")).not_to_have_text("—")
        panel = self.page.locator("#collection-stats")
        if panel.evaluate("element => element.tagName === 'DETAILS' && !element.open"):
            panel.locator(":scope > summary").click()
        return panel

    def aggregate(self, rows, **options):
        return self.page.evaluate(
            "({rows, options}) => window.VLNCollectionStats.aggregate(rows, options)",
            {"rows": rows, "options": {"today": "2026-10-13", "range": "all", **options}},
        )

    def recording_date(self, row):
        return self.page.evaluate("row => window.VLNCollectionStats.recordingDate(row)", row)

    def test_date_normalization_beijing_boundary_and_offsets(self):
        self.open()
        cases = [
            ("2026-10-07T15:59:59Z", "2026-10-07"),
            ("2026-10-07T16:00:00Z", "2026-10-08"),
            ("2026-10-07T23:59:59+08:00", "2026-10-07"),
            ("2026-10-08T00:00:00+08:00", "2026-10-08"),
            ("2026-10-07T17:00:00+02:00", "2026-10-07"),
            ("2026-10-07T18:00:00+02:00", "2026-10-08"),
        ]
        for timestamp, expected in cases:
            with self.subTest(timestamp=timestamp):
                result = self.recording_date(self.row("plain", timestamp))
                self.assertEqual(expected, result["date"])
                self.assertEqual("started_at", result["source"])

    def test_recording_date_not_title_or_batch_date_and_valid_id_fallback(self):
        self.open()
        result = self.recording_date(self.row("plain", None, title="20261007_ObjectNav_renamed", batch_date="20261007"))
        self.assertIsNone(result["date"])
        self.assertEqual("unknown", result["source"])
        result = self.recording_date(self.row("rec_20260924_111443_f0262fcb", None))
        self.assertEqual("2026-09-24", result["date"])
        self.assertEqual("session_id", result["source"])
        # A real metadata timestamp wins over a conflicting date in the ID.
        result = self.recording_date(self.row("rec_20260924_111443_f0262fcb", "2026-10-07T10:00:00+08:00"))
        self.assertEqual("2026-10-07", result["date"])
        self.assertEqual("started_at", result["source"])

    def test_invalid_calendar_dates_are_unknown_not_silently_rolled_over(self):
        self.open()
        for timestamp in ["not-a-date", "2026-02-30T10:00:00Z", "2026-13-01T10:00:00Z"]:
            with self.subTest(timestamp=timestamp):
                result = self.recording_date(self.row("plain", timestamp))
                self.assertIsNone(result["date"])
        self.assertIsNone(self.recording_date(self.row("rec_20260230_010000_bad", None))["date"])

    def test_naive_and_date_only_timestamps_are_not_laptop_timezone(self):
        self.open()
        result = self.recording_date(self.row("plain", "2026-10-07T23:59:59"))
        self.assertIsNone(result["date"])
        self.assertEqual("unknown", result["source"])
        result = self.recording_date(self.row("plain", "2026-10-07"))
        self.assertEqual("2026-10-07", result["date"])

    def test_counts_deduplicate_sessions_and_fill_zero_days(self):
        self.open()
        rows = self.sessions + [dict(self.sessions[0]), {"started_at": "2026-10-09T00:00:00Z"}]
        result = self.aggregate(rows)
        self.assertEqual(5, result["totalCount"])
        self.assertEqual(4, result["rangeCount"])
        self.assertEqual(1, result["todayCount"])
        self.assertEqual(4, result["weekCount"])
        self.assertEqual(1, result["unknownDateCount"])
        self.assertEqual(1, result["fallbackDateCount"])
        self.assertEqual(1, result["duplicateCount"])
        self.assertEqual(1, result["invalidIdCount"])
        daily = {day["date"]: day["count"] for day in result["daily"]}
        self.assertEqual({"2026-10-07": 1, "2026-10-08": 1, "2026-10-09": 1,
                          "2026-10-10": 0, "2026-10-11": 0, "2026-10-12": 0,
                          "2026-10-13": 1}, daily)

    def test_unknown_duration_is_not_coerced_to_zero_or_duplicate_counted(self):
        self.open()
        rows = [self.row("known", "2026-10-13T01:00:00+08:00", duration_s=120),
                self.row("unknown", "2026-10-13T02:00:00+08:00", duration_s=None),
                self.row("negative", "2026-10-13T03:00:00+08:00", duration_s=-1),
                self.row("zero", "2026-10-13T04:00:00+08:00", duration_s=0)]
        result = self.aggregate(rows)
        self.assertEqual(4, result["rangeCount"])
        self.assertEqual(120, result["rangeDuration"])
        self.assertEqual(2, result["rangeUnknownDuration"])
        self.assertEqual(2, result["daily"][0]["unknown_duration"])

    def test_custom_range_inclusive_and_robot_filter(self):
        self.open()
        result = self.aggregate(self.sessions, range="custom", start="2026-10-07", end="2026-10-09", robot="EX001")
        self.assertEqual(2, result["rangeCount"])
        self.assertEqual(60, result["rangeDuration"])
        self.assertEqual(1, result["rangeUnknownDuration"])
        self.assertEqual([1, 0, 1], [day["count"] for day in result["daily"]])
        result = self.aggregate(self.sessions, range="custom", start="2026-10-08", end="2026-10-08", robot="EX002")
        self.assertEqual(1, result["rangeCount"])
        self.assertEqual(120, result["rangeDuration"])

    def test_reverse_range_reports_error_and_empty_dataset_is_valid_zero(self):
        self.open()
        reverse = self.aggregate(self.sessions, range="custom", start="2026-10-09", end="2026-10-07")
        self.assertTrue(reverse["error"])
        self.assertEqual([], reverse["daily"])
        empty = self.aggregate([], range="7")
        self.assertFalse(empty["error"])
        self.assertEqual(0, empty["totalCount"])
        self.assertEqual(0, empty["rangeCount"])
        self.assertEqual(7, len(empty["daily"]))
        self.assertTrue(all(day["count"] == 0 for day in empty["daily"]))

    def test_both_entrypoints_mount_one_panel_and_refresh_updates_count(self):
        for entry in ["data.html", "qc.html"]:
            with self.subTest(entry=entry):
                self.open(entry)
                expect(self.page.locator("#collection-today")).to_have_text("1 条")
                self.page.locator("#collection-range").select_option("7")
                expect(self.page.locator(".collection-bar[data-date='2026-10-13']")).to_have_attribute("data-count", "1")
                self.page.locator("#collection-refresh").click()
                expect(self.page.locator("#collection-stats")).to_have_count(1)
                expect(self.page.locator("#collection-today")).to_have_text("1 条")
        self.sessions.append(self.row("new", "2026-10-13T04:00:00+08:00", "EX001", 50))
        self.page.locator("#collection-refresh").click()
        expect(self.page.locator("#collection-today")).to_have_text("2 条")
        expect(self.page.locator("#collection-stats")).to_have_count(1)

    def test_filters_are_independent_of_playback_and_dirty_qc_document(self):
        self.open("qc.html")
        expect(self.page.locator("#qc-add-segment")).to_be_enabled()
        self.page.locator("#qc-team-operator").select_option("flash")
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="task_type"]').select_option("PointNav")
        self.page.locator('[data-key="instruction"]').fill("导航到门口，不应被统计筛选改变")
        self.page.locator('[data-key="nav_start"]').fill("1")
        self.page.locator('[data-key="nav_stop"]').fill("30")
        selected_id = self.page.locator("#session-id").inner_text()
        self.page.locator("#collection-range").select_option("custom")
        self.page.locator("#collection-start").fill("2026-10-08")
        self.page.locator("#collection-end").fill("2026-10-09")
        self.page.locator("#collection-robot").select_option("EX002")
        expect(self.page.locator("#collection-range-count")).to_have_text("1 条")
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到门口，不应被统计筛选改变")
        expect(self.page.locator("#session-id")).to_have_text(selected_id)
        self.assertTrue(self.page.evaluate("window.VLNQC.isDirty()"))
        self.page.locator("#collection-refresh").click()
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("导航到门口，不应被统计筛选改变")
        self.assertTrue(self.page.evaluate("window.VLNQC.isDirty()"))

    def test_refresh_failure_marks_stale_data_not_successful_zero(self):
        self.open()
        old_bars = self.page.locator("#collection-chart").inner_html()
        self.sessions_error = True
        self.page.locator("#collection-refresh").click()
        expect(self.page.locator("#collection-message")).to_contain_text("失败")
        expect(self.page.locator("#collection-today")).to_have_text("1 条")
        expect(self.page.locator("#collection-range-count")).to_have_text("4 条")
        self.assertEqual(old_bars, self.page.locator("#collection-chart").inner_html())
        self.page.locator(".collection-bar[data-date='2026-10-13']").click()
        expect(self.page.locator("#collection-message")).to_contain_text("失败")
        expect(self.page.locator("#collection-message")).to_contain_text("2026-10-13")
        self.sessions_error = False
        self.page.locator("#collection-refresh").click()
        expect(self.page.locator("#collection-today")).to_have_text("1 条")

    def test_initial_failure_is_not_presented_as_zero_collection(self):
        self.sessions_error = True
        self.page.goto("http://daily.test/data.html")
        expect(self.page.locator("#collection-stats")).to_have_count(1)
        expect(self.page.locator("#collection-message")).to_contain_text("失败")
        expect(self.page.locator("#collection-today")).to_have_text("—")
        expect(self.page.locator("#collection-range-count")).to_have_text("—")

    def test_malformed_catalog_is_error_not_empty_and_retains_previous_bars(self):
        self.open()
        old_bars = self.page.locator("#collection-chart").inner_html()
        self.sessions_payload = {"sessions": None, "storage_mode": "cpfs"}
        self.page.locator("#collection-refresh").click()
        expect(self.page.locator("#collection-message")).to_contain_text("失败")
        expect(self.page.locator("#collection-range-count")).to_have_text("4 条")
        self.assertEqual(old_bars, self.page.locator("#collection-chart").inner_html())

    def test_visible_custom_range_error_and_empty_catalog(self):
        self.open()
        self.page.locator("#collection-range").select_option("custom")
        self.page.locator("#collection-start").fill("2026-10-13")
        self.page.locator("#collection-end").fill("2026-10-07")
        expect(self.page.locator("#collection-message")).to_contain_text("开始日期不能晚于结束日期")
        expect(self.page.locator(".collection-bar")).to_have_count(0)
        self.page.locator("#collection-range").select_option("7")
        self.sessions = []
        self.page.locator("#collection-refresh").click()
        expect(self.page.locator("#collection-today")).to_have_text("0 条")
        expect(self.page.locator("#collection-range-count")).to_have_text("0 条")
        expect(self.page.locator("#collection-message")).to_contain_text("当前没有")
        expect(self.page.locator(".collection-bar")).to_have_count(7)

    def test_overlarge_date_range_is_bounded(self):
        self.open()
        result = self.aggregate(self.sessions, range="custom", start="2000-01-01", end="2026-10-13")
        self.assertTrue(result["error"])
        self.assertEqual([], result["daily"])

    def test_untrusted_robot_and_title_are_text_not_html(self):
        robot = '<img src=x onerror="window.dailyXss=true">'
        self.sessions = [self.row("html", "2026-10-13T01:00:00+08:00", robot,
                                  title='<script>window.dailyXss=true</script>')]
        self.open()
        self.page.locator("#collection-robot").select_option(robot)
        expect(self.page.locator("#collection-range-count")).to_have_text("1 条")
        self.assertFalse(self.page.evaluate("Boolean(window.dailyXss)"))
        expect(self.page.locator("#collection-stats img, #collection-stats script")).to_have_count(0)
        self.assertIn(robot, self.page.locator("#collection-robot").inner_text())

    def test_mobile_layout_has_no_horizontal_page_overflow(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        for entry in ["data.html", "qc.html"]:
            with self.subTest(entry=entry):
                self.open(entry)
                self.page.locator("#collection-range").select_option("30")
                widths = self.page.evaluate("() => ({viewport: document.documentElement.clientWidth, body: document.body.scrollWidth, page: document.documentElement.scrollWidth})")
                self.assertLessEqual(widths["body"], widths["viewport"] + 1)
                self.assertLessEqual(widths["page"], widths["viewport"] + 1)
                self.page.locator("#collection-range").select_option("custom")
                widths = self.page.evaluate("() => ({viewport: document.documentElement.clientWidth, body: document.body.scrollWidth})")
                self.assertLessEqual(widths["body"], widths["viewport"] + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
