"""Offline multimodal replay checks; optional browser tests use local Edge only."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from replay_server import MULTIMODAL_SCHEMA, pipeline_status, telemetry_rows
from test_replay_server import HttpReplayTests, ReplayFixture, RUN_ID, write_json


def install_multimodal(fixture, rows, kind="trajectory"):
    path = fixture.derived / (kind + ".jsonl")
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    write_json(fixture.derived / "multimodal.json", {
        "schema_version": MULTIMODAL_SCHEMA, "time_origin_ns": 1000000000,
        "topics": [{"topic": "/odom", "type": "nav_msgs/msg/Odometry", "count": len(rows), "role": kind}],
        kind: {"path": "derived/" + path.name, "count": len(rows), "frame_ids": ["map", "odom"]},
        "videos": [{"path": "derived/head_rgb.mp4", "start_offset_s": 2.5}],
        "warnings": [],
    })
    return path


class MultimodalCatalogTests(ReplayFixture):
    def test_old_session_has_explicit_absence_and_video_compatibility(self):
        detail = self.catalog.detail(RUN_ID, self.session)
        self.assertFalse(detail["multimodal"]["available"])
        for kind in ("trajectory", "joints", "commands", "poses"):
            result = self.catalog.telemetry(self.session, kind)
            self.assertFalse(result["available"])
            self.assertEqual(result["rows"], [])

    def test_pending_playback_never_publishes_partially_written_video(self):
        write_json(self.derived / "playback.json", {"status": "processing", "videos": [{"path": "derived/head_rgb.mp4"}]})
        playback = self.catalog.playback(self.session)
        self.assertEqual(playback["status"], "processing")
        self.assertEqual(playback["videos"], [])
        write_json(self.derived / "playback.json", {"status": "failed"})
        self.assertEqual(self.catalog.playback(self.session)["status"], "failed")

    def test_source_multimodal_requires_ready_browser_sidecar_and_deduplicates_sources(self):
        install_multimodal(self, [])
        self.assertEqual(self.catalog.playback(self.session)["status"], "processing")
        self.assertEqual(self.catalog.playback(self.session)["videos"], [])
        (self.derived / "head_rgb_web.mp4").write_bytes(self.payload)
        adapted = {"path": "derived/head_rgb_web.mp4", "source_path": "derived/head_rgb.mp4", "start_offset_s": 2.5}
        write_json(self.derived / "playback.json", {"status": "ready", "videos": [adapted, adapted]})
        self.assertEqual(self.catalog.playback(self.session)["videos"], [adapted])

    def test_multimodal_preserves_offsets_and_separate_coordinate_frames(self):
        rows = [{"t": index / 10, "topic": "/odom", "frame_id": frame, "x": index, "y": 0}
                for index, frame in enumerate(["map", "odom", "map", "odom"])]
        install_multimodal(self, rows)
        detail = self.catalog.detail(RUN_ID, self.session)
        self.assertEqual(detail["multimodal"]["videos"][0]["start_offset_s"], 2.5)
        result = self.catalog.telemetry(self.session, "trajectory", topic="/odom", frame_id="map")
        self.assertEqual([row["frame_id"] for row in result["rows"]], ["map", "map"])
        self.assertEqual({group["frame_id"] for group in result["groups"]}, {"map", "odom"})

    def test_metadata_cannot_redirect_telemetry_outside_session(self):
        secret = self.base / "secret.jsonl"
        secret.write_text('{"t":0,"secret":"private"}\n', encoding="utf-8")
        for unsafe in ("../secret.jsonl", str(secret), "derived\\trajectory.jsonl", "C:/secret.jsonl"):
            with self.subTest(path=unsafe):
                write_json(self.derived / "multimodal.json", {
                    "schema_version": MULTIMODAL_SCHEMA,
                    "trajectory": {"path": unsafe, "count": 1},
                })
                self.assertNotIn("trajectory", self.catalog.multimodal(self.session))
                self.assertEqual(self.catalog.telemetry(self.session, "trajectory")["rows"], [])

    def test_telemetry_symlink_cannot_escape_session(self):
        outside = self.base / "private.jsonl"
        outside.write_text('{"t":0}\n', encoding="utf-8")
        self.make_symlink(self.derived / "escape.jsonl", outside)
        write_json(self.derived / "multimodal.json", {
            "schema_version": MULTIMODAL_SCHEMA, "joints": {"path": "derived/escape.jsonl", "count": 1},
        })
        self.assertFalse(self.catalog.telemetry(self.session, "joints")["available"])

    def test_streaming_downsampling_bounds_points_and_preserves_endpoints(self):
        rows = [{"t": index / 100, "topic": "/odom", "frame_id": "odom", "x": index, "y": 0} for index in range(10001)]
        path = install_multimodal(self, rows)
        original_open = Path.open
        test = self

        class GuardedReader:
            def __init__(self, stream): self.stream = stream
            def __enter__(self): return self
            def __exit__(self, *args): return self.stream.__exit__(*args)
            def __getattr__(self, name): return getattr(self.stream, name)
            def read(self, size=-1):
                test.assertGreater(size, 0)
                test.assertLessEqual(size, 65537)
                return self.stream.read(size)
            def readline(self, size=-1):
                test.assertGreater(size, 0)
                test.assertLessEqual(size, 65537)
                return self.stream.readline(size)

        def guarded_open(file, *args, **kwargs):
            stream = original_open(file, *args, **kwargs)
            return GuardedReader(stream) if file == path else stream

        with patch.object(Path, "open", guarded_open), patch.object(Path, "read_text", side_effect=AssertionError("must stream")):
            result = telemetry_rows(path, "trajectory", limit=100)
        self.assertLessEqual(result["returned_count"], 100)
        self.assertEqual(result["matched_count"], 10001)
        self.assertEqual(result["downsampled_count"], 10001 - result["returned_count"])
        self.assertEqual(result["rows"][0]["t"], 0)
        self.assertEqual(result["rows"][-1]["t"], 100)
        self.assertFalse(result["truncated"])

    def test_scan_limit_reports_partial_count_and_truncation(self):
        path = install_multimodal(self, [{"t": index, "topic": "/odom"} for index in range(100)])
        with patch("replay_server.TELEMETRY_MAX_SCAN_ROWS", 10):
            result = telemetry_rows(path, "trajectory")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["scanned_count"], 10)
        self.assertEqual(result["returned_count"], 10)

    def test_bad_and_oversized_lines_do_not_hide_later_valid_rows(self):
        path = install_multimodal(self, [])
        path.write_bytes(b'{"t":0,"topic":"/odom"}\n' + b"x" * 100000 + b'\nnot-json\n'
                         b'{"t":NaN}\n{"t":1,"nested":Infinity}\n{"t":2,"topic":"/odom"}\n')
        result = telemetry_rows(path, "trajectory")
        self.assertEqual([row["t"] for row in result["rows"]], [0, 2])
        self.assertEqual(result["invalid_count"], 4)

    def test_pipeline_status_only_exposes_safe_fields(self):
        status = self.base / "worker_status.json"
        write_json(status, {"state": "idle", "updated_at": "2026-09-21T08:00:00Z", "synced_count": 4,
                            "last_error_code": "https://user:secret@host", "password": "secret", "traceback": "credentials"})
        result = pipeline_status(status)
        self.assertEqual(result["state"], "idle")
        self.assertEqual(result["synced_count"], 4)
        self.assertNotIn("password", result)
        self.assertNotIn("traceback", result)
        self.assertNotIn("last_error_code", result)
        self.assertEqual(pipeline_status(None), {"available": False, "state": "unconfigured"})


class MultimodalHttpTests(HttpReplayTests):
    def test_telemetry_query_filters_and_input_validation(self):
        install_multimodal(self, [{"t": index, "topic": "/odom", "frame_id": "map" if index % 2 else "odom"}
                                  for index in range(50)])
        endpoint = f"/api/runs/{RUN_ID}/telemetry"
        status, _, body = self.request(path=endpoint + "?kind=trajectory&frame_id=map&start=10&end=20&limit=3")
        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(result["matched_count"], 5)
        self.assertLessEqual(len(result["rows"]), 3)
        self.assertTrue(all(row["frame_id"] == "map" and 10 <= row["t"] <= 20 for row in result["rows"]))
        for query in ("kind=../episode.json", "limit=0", "limit=9000000", "limit=abc", "start=nan", "end=inf", "start=3&end=1"):
            with self.subTest(query=query):
                self.assertEqual(self.request(path=endpoint + "?" + query)[0], 400)
        self.assertEqual(json.loads(self.request(path="/api/pipeline")[2])["state"], "unconfigured")
        (self.session / "CPFS_READY").unlink()
        self.assertEqual(self.request(path=endpoint)[0], 404)

    @unittest.skipUnless(os.environ.get("VLN_BROWSER_TESTS") == "1", "Set VLN_BROWSER_TESTS=1 for local Edge UI tests")
    def test_browser_telemetry_coordinates_polling_and_pending_video(self):
        from playwright.sync_api import sync_playwright
        self.static = Path(__file__).parent / "replay_static"
        # The server holds its original static path; place the real page there.
        (self.base / "static" / "index.html").write_bytes((self.static / "index.html").read_bytes())
        install_multimodal(self, [{"t": i / 10, "topic": "/odom", "frame_id": frame, "x": i, "y": i / 2}
                                  for i, frame in enumerate(["map", "odom"] * 10)])
        metadata = json.loads((self.derived / "multimodal.json").read_text(encoding="utf-8"))
        for kind, rows in {
            "joints": [{"t": i / 10, "topic": "/joint_states", "frame_id": "base", "name": ["arm_joint", "gripper"], "position": [i / 10, i / 100], "velocity": [0.1, 0.01], "effort": []} for i in range(20)],
            "commands": [{"t": 0.5, "topic": "/arm/command", "frame_id": "base", "data": {"requested_joint": 9}}],
            "poses": [{"t": 0.5, "topic": "/tool/pose", "frame_id": "base", "x": 1, "y": 2, "z": 3}],
        }.items():
            path = self.derived / (kind + ".jsonl")
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
            metadata[kind] = {"path": "derived/" + path.name, "count": len(rows)}
        (self.derived / "wrist_rgb.mp4").write_bytes(self.payload)
        metadata["videos"].append({"path": "derived/wrist_rgb.mp4", "label": "Wrist RGB", "start_offset_s": 0.5})
        write_json(self.derived / "multimodal.json", metadata)
        adapted = []
        for row in metadata["videos"]:
            path = row["path"].replace('.mp4', '_web.mp4')
            (self.session / path).write_bytes(self.payload)
            adapted.append({**row, "path": path, "source_path": row["path"], "codec": "h264"})
        write_json(self.derived / "playback.json", {"status": "ready", "videos": adapted})
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{self.server.server_port}/", wait_until="networkidle")
            page.wait_for_function("document.querySelectorAll('.modality select option').length >= 2")
            self.assertEqual(page.locator(".modality").count(), 4)
            group = page.get_by_label("底盘实测轨迹主题及坐标系")
            self.assertEqual(group.locator("option").count(), 2)
            group.select_option(index=1)
            page.wait_for_function("document.querySelector('.modality .sample-note').textContent.includes('匹配 10 条')")
            page.get_by_label("bag 相对时间").evaluate("node => { node.value='1.1'; node.dispatchEvent(new Event('input', {bubbles:true})); }")
            self.assertIn("frame_id: odom", page.locator(".modality pre").first.inner_text())
            self.assertIn("1.100", page.locator(".joint-table").inner_text())
            self.assertIn("requested_joint", page.locator(".modality").nth(2).inner_text())
            self.assertIn("不代表机械臂已执行到位", page.locator(".modality").nth(2).inner_text())
            page.get_by_label("选择关节", exact=True).select_option("gripper")
            self.assertEqual(page.locator(".modality").nth(1).locator("svg polyline").count(), 1)
            self.assertEqual(page.get_by_label("选择视频").locator("option").count(), 2)
            page.get_by_label("选择视频").select_option(index=1)
            self.assertIn("+0.500 秒", page.locator(".video-area").inner_text())
            page.get_by_label("播放速度").select_option("2")
            page.evaluate("window.savedVideo = document.querySelector('video'); window.savedVersion = state.detailVersion")
            page.get_by_role("button", name="刷新", exact=True).click()
            page.wait_for_function("!document.querySelector('#refresh').disabled")
            self.assertTrue(page.evaluate("window.savedVideo === document.querySelector('video') && window.savedVersion === state.detailVersion"))
            self.assertEqual(page.get_by_label("播放速度").input_value(), "2")
            page.set_viewport_size({"width": 390, "height": 844})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
            write_json(self.derived / "playback.json", {"status": "processing", "videos": []})
            page.locator("#runs .run").first.click()
            page.wait_for_function("document.querySelector('.player-caption')?.textContent.includes('处理中')")
            self.assertEqual(page.locator("video").count(), 0)
            self.assertEqual(errors, [])
            browser.close()


def load_tests(loader, _tests, _pattern):
    # Reuse the HTTP fixture helpers; its inherited protocol cases are already
    # collected in test_replay_server, so do not report those cases twice.
    suite = loader.loadTestsFromTestCase(MultimodalCatalogTests)
    suite.addTests(MultimodalHttpTests(name) for name in sorted(vars(MultimodalHttpTests))
                   if name.startswith("test_"))
    return suite


if __name__ == "__main__":
    unittest.main(verbosity=2)
