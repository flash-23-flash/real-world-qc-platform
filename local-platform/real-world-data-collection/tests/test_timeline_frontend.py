"""Browser regression checks with explicit TEST FIXTURE data, never real recordings.

Run: .tmp/vln-replay-tools/Scripts/python.exe artifacts/vln_realworld_pipeline_20260918/test_timeline_frontend.py
"""
import base64
import json
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).parent
STATIC = ROOT / "replay_static"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aL1EAAAAASUVORK5CYII=")
TOPICS = [
    {"id": "rgb", "topic": "/camera/head/rgb", "type": "sensor_msgs/msg/Image", "kind": "image"},
    {"id": "depth", "topic": "/camera/head/depth", "type": "sensor_msgs/msg/Image", "kind": "depth"},
    {"id": "pose", "topic": "/tracked_pose", "type": "geometry_msgs/msg/PoseStamped", "kind": "pose"},
    {"id": "joint", "topic": "/joint_states", "type": "sensor_msgs/msg/JointState", "kind": "joints"},
    {"id": "late", "topic": "/late_topic", "type": "std_msgs/msg/String", "kind": "generic"},
] + [{"id": f"x{i}", "topic": f"/extra/{i}", "type": "std_msgs/msg/String", "kind": "generic"} for i in range(28)]
for topic in TOPICS:
    topic.update(message_count=11, first_t=0, last_t=10)


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, payload, content_type="application/json", status=200):
        raw = json.dumps(payload).encode() if content_type == "application/json" else payload
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_GET(self):
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        path = url.path
        if path in ("/timeline.html", "/timeline.js", "/timeline.css"):
            content_type = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css"}[Path(path).suffix]
            return self.respond((STATIC / path.lstrip("/")).read_bytes(), content_type)
        if path == "/pixel.png":
            return self.respond(PNG, "image/png")
        if path == "/api/timeline/sessions":
            return self.respond({"storage_mode": "local", "sessions": [
                {"id": "fixture_a", "title": "TEST FIXTURE A · 非真实录制", "robot_id": "fixture_robot", "status": "ready", "duration_s": 10, "size_bytes": 12345678},
                {"id": "fixture_b", "title": "TEST FIXTURE B · 非真实录制", "robot_id": "fixture_robot", "status": "ready", "duration_s": 10, "size_bytes": 12345678},
                {"id": "fixture_pending", "title": "TEST FIXTURE · 下载中", "robot_id": "fixture_robot", "status": "copying", "completed_bytes": 500, "total_bytes": 1000, "size_bytes": 1000},
            ]})
        if path in ("/api/timeline/fixture_a", "/api/timeline/fixture_b"):
            return self.respond({"id": path.rsplit("/", 1)[1], "duration_s": 10, "clock": "bag_log_time", "topics": TOPICS, "files": [{"name": "test.bag", "url": "/test.bag"}, {"name": "unsafe", "url": "javascript:alert(1)"}]})
        if path.endswith("/snapshot"):
            t = float(params["t"][0])
            if t == 8:
                time.sleep(0.4)
            samples = []
            for tid in params.get("topics", [""])[0].split(","):
                topic = next(item for item in TOPICS if item["id"] == tid)
                sample_t = 0 if tid == "joint" else math.floor(t)
                sample = {**topic, "topic_id": tid, "t": sample_t, "age_s": t - sample_t, "status": "empty" if tid == "late" and t < 5 else "ok", "bag_timestamp_ns": "1790000000000000000", "header_timestamp_ns": "1790000000000000000", "frame_id": "map", "payload": {"session": "fixture_b" if "fixture_b" in path else "fixture_a", "t": sample_t, "text": '<img src=x onerror="window.INJECTED=true">'}}
                if tid in ("rgb", "depth"):
                    sample["image_url"] = "/pixel.png"
                if tid == "joint":
                    sample["payload"].update(name=["arm_joint_1", "gripper_width"], position=[0.1, 0.03])
                samples.append(sample)
            return self.respond({"t": t, "duration_s": 10, "samples": samples})
        if path.endswith("/trajectory"):
            return self.respond({"topic_id": "pose", "groups": [{"frame_id": frame, "points": [{"t": float(t), "x": t / 2, "y": math.sin(t / 3), "z": 0, "yaw": t / 20} for t in range(11)]} for frame in ("map", "odom")], "sampled": False})
        if path.endswith("/step"):
            t = float(params["t"][0])
            result = math.floor(t) + 1 if params["direction"][0] == "next" else math.ceil(t) - 1
            return self.respond({"t": result if 0 <= result <= 10 else None})
        return self.respond({"error": "fixture route missing"}, status=404)


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    errors = []
    checks = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 1600, "height": 1120})
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{server.server_port}/timeline.html")
            page.wait_for_function("document.querySelector('#snapshot-state').textContent.startsWith('已定位')")
            # Depth remains available but is no longer fetched by default.
            assert page.locator("#cameras img:visible").count() == 1
            page.get_by_role("checkbox", name="同步回放 /camera/head/depth", exact=True).check()
            page.wait_for_function("document.querySelectorAll('#cameras img:not([hidden])').length === 2")
            assert page.locator("#trajectory-frame option").count() == 2
            assert page.locator("#health-text").inner_text() == "本地文件回放"
            assert page.locator("#downloads a").count() == 1
            checks.append("metadata_images_trajectory_download_url_safety")
            page.locator("#jump-time").fill("3.5")
            page.locator("#jump").click()
            page.wait_for_function("document.querySelector('#snapshot-state').textContent.includes('00:03.500')")
            assert "已陈旧" in page.locator("#sample-rows").inner_text()
            assert page.locator("#joint-values .joint-row").count() == 2
            page.locator("#json-tab").click()
            assert "onerror" in page.locator("#message-json").inner_text()
            assert page.evaluate("window.INJECTED === undefined")
            checks.append("single_time_cursor_age_joint_fields_xss_text_only")
            page.locator("#step-forward").click()
            page.wait_for_function("document.querySelector('#snapshot-state').textContent.includes('00:04.000')")
            page.locator("#step-back").click()
            page.wait_for_function("document.querySelector('#snapshot-state').textContent.includes('00:03.000')")
            checks.append("topic_message_time_step")
            page.locator("#seek").evaluate("e=>{e.value=8;e.dispatchEvent(new Event('input'));e.dispatchEvent(new Event('change'))}")
            page.wait_for_timeout(100)
            page.locator("#seek").evaluate("e=>{e.value=2;e.dispatchEvent(new Event('input'));e.dispatchEvent(new Event('change'))}")
            page.wait_for_function("document.querySelector('#snapshot-state').textContent.includes('00:02.000')")
            page.wait_for_timeout(450)
            assert page.locator("#metric-time").inner_text() == "00:02.000"
            checks.append("async_seek_cancellation")
            page.locator("#seek").evaluate("e=>{e.value=8;e.dispatchEvent(new Event('change'))}")
            page.wait_for_timeout(80)
            page.locator('[data-session-id="fixture_b"]').click()
            page.wait_for_function("document.querySelector('#snapshot-state').textContent.includes('00:00.000')")
            page.wait_for_timeout(450)
            assert "fixture_b" in page.locator("#message-json").inner_text()
            assert page.locator("#metric-time").inner_text() == "00:00.000"
            checks.append("cross_session_generation_guard")
            page.locator("#select-visible").click()
            assert page.locator("#topics input:checked").count() == 24
            page.locator("#topic-search").fill("late_topic")
            assert page.locator("#topics .topic-row").count() == 1
            page.wait_for_function("document.querySelector('#sample-rows').textContent.includes('无历史样本')")
            page.locator("#topic-search").fill("")
            checks.append("topic_search_batch_limit_no_future_sample")
            page.locator("#play").click()
            page.wait_for_timeout(650)
            page.locator("#play").click()
            assert float(page.locator("#seek").input_value()) > 0.4
            page.locator("#speed").select_option("2")
            checks.append("play_pause_speed")
            page.locator("#trajectory-frame").select_option("1")
            assert "odom" in page.locator("#frame-label").inner_text()
            page.locator("#trajectory").hover()
            page.mouse.wheel(0, -100)
            page.locator("#fit-map").click()
            checks.append("frame_isolation_map_zoom_fit")
            page.evaluate("() => {window.__originalMap=document.querySelector('#trajectory'); window.__originalMapPanel=document.querySelector('.trajectory-panel');}")
            page.locator("#clear-topics").click()
            assert page.locator("#cameras .trajectory-panel").count() == 1
            page.locator("#select-visible").click()
            page.wait_for_function("() => document.querySelector('#snapshot-state').textContent.startsWith('已定位')")
            assert page.evaluate("() => document.querySelectorAll('#trajectory').length===1 && document.querySelector('#trajectory')===window.__originalMap && document.querySelector('.trajectory-panel')===window.__originalMapPanel && document.querySelector('.trajectory-panel').parentElement.id==='cameras'")
            page.locator("#fit-map").click()
            checks.append("camera_selection_preserves_original_inline_trajectory")
            page.screenshot(path=str(ROOT / "timeline_frontend_fixture_desktop.png"), full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "mobile horizontal overflow"
            page.screenshot(path=str(ROOT / "timeline_frontend_fixture_mobile.png"), full_page=True)
            checks.append("responsive_390px_no_horizontal_overflow")
            page.locator('[data-session-id="fixture_pending"]').click()
            assert page.locator("#play").is_disabled()
            assert page.locator("#transfer-strip").is_visible()
            assert page.locator("#transfer-progress").get_attribute("value") == "0.5"
            checks.append("copying_progress_no_incomplete_replay")
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
    print(json.dumps({"status": "passed", "fixture_only": True, "checks": checks, "page_errors": errors}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
