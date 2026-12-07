"""Synthetic-only pause detection and timeline interaction regression tests."""
import json
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from test_timeline_frontend import FixtureHandler, STATIC, TOPICS


class PauseFixtureHandler(FixtureHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path.endswith("/trajectory"):
            topic = parse_qs(url.query).get("topic", ["pose"])[0]
            if topic == "slow_pose":
                time.sleep(0.4)
            stopped = "fixture_a" in url.path
            points = [{"t": t, "x": t if t < 2 else 2 if t <= 5 else t-3,
                       "y": 0, "yaw": 0} for t in range(11)]
            moving = [{"t": t, "x": t, "y": 0, "yaw": 0} for t in range(11)]
            return self.respond({"sampled": True, "groups": [
                {"frame_id": "map", "points": points if stopped else moving},
                {"frame_id": "odom", "points": moving},
            ]})
        return super().do_GET()


def main():
    TOPICS.extend([
        {"id": "slow_pose", "topic": "/slow_pose", "type": "geometry_msgs/msg/PoseStamped",
         "kind": "pose", "message_count": 11, "first_t": 0, "last_t": 10},
        {"id": "planned_path", "topic": "/planned_path", "type": "nav_msgs/msg/Path",
         "kind": "path", "message_count": 11, "first_t": 0, "last_t": 10},
        {"id": "arm_pose", "topic": "/left_arm/end_pose", "type": "geometry_msgs/msg/PoseStamped",
         "kind": "pose", "message_count": 11, "first_t": 0, "last_t": 10},
    ])
    source = (STATIC / "timeline.js").read_text(encoding="utf-8")
    detection = source.split("// PAUSE_DETECTION_START", 1)[1].split("// PAUSE_DETECTION_END", 1)[0]
    # Strip the prose after START on that same comment line.
    detection = detection.split("\n", 1)[1]
    server = ThreadingHTTPServer(("127.0.0.1", 0), PauseFixtureHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    errors, checks = [], []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 1600, "height": 1100})
            page.on("pageerror", lambda error: errors.append(str(error)))
            results = page.evaluate("""source => {
              const detect = new Function(source+';return detectStationaryIntervals;')();
              const stationary = [0,1,2,3].map(t=>({t,x:1,y:2,yaw:0}));
              const run = points=>detect(points,20);
              const cases = {
                stationary: run(stationary).length===1 && run(stationary)[0].end===3,
                moving: run(stationary.map(p=>({...p,x:p.t}))).length===0,
                turning: run(stationary.map(p=>({...p,yaw:p.t*.2}))).length===0,
                missing_yaw: run(stationary.map(p=>({...p,yaw:null}))).length===0,
                gaps: run([0,1,5,6].map(t=>({t,x:0,y:0,yaw:0}))).length===0,
                invalid_position: run(stationary.map(p=>({...p,x:p.t===1?null:1}))).length===0,
                duplicate_time: run([0,1,1,2].map(t=>({t,x:0,y:0,yaw:0}))).length===0,
                reversed_time: run([0,1,.5,1.5].map(t=>({t,x:0,y:0,yaw:0}))).length===0,
                short_interval: run(stationary.slice(0,2)).length===0,
                two_samples_only: run([stationary[0],{...stationary[1],t:2.5}]).length===0,
                yaw_wrap: run(stationary.map(p=>({...p,yaw:p.t%2?Math.PI-.001:-Math.PI+.001}))).length===1,
                no_extrapolation: detect(stationary,100)[0].end===3,
                empty: run([]).length===0,
              };
              return cases;
            }""", detection)
            assert all(results.values()), results
            checks.extend(results)
            page.goto(f"http://127.0.0.1:{server.server_port}/timeline.html")
            page.wait_for_function("document.querySelectorAll('.pause-marker').length===1")
            assert "00:02.000" in page.locator(".pause-marker").get_attribute("title")
            page.locator(".pause-marker").click()
            page.wait_for_function("document.querySelector('#snapshot-state').textContent.includes('00:02.000')")
            checks.append("click_pause_seeks_to_start")
            page.locator("#trajectory-frame").select_option("1")
            assert page.locator(".pause-marker").count() == 0
            checks.append("coordinate_frame_isolation")
            page.locator("#trajectory-topic").select_option("planned_path")
            page.wait_for_function("document.querySelector('#pause-summary').textContent.includes('路径不能判断停顿')")
            assert page.locator(".pause-marker").count() == 0
            checks.append("planned_path_not_actual_stop")
            page.locator("#trajectory-topic").select_option("arm_pose")
            page.wait_for_function("document.querySelector('#pause-summary').textContent.includes('不使用机械臂')")
            assert page.locator(".pause-marker").count() == 0
            checks.append("arm_pose_not_robot_stop")
            page.locator("#trajectory-topic").select_option("slow_pose")
            page.wait_for_timeout(70)
            page.locator('[data-session-id="fixture_b"]').click()
            page.wait_for_function("document.querySelector('#pause-summary').textContent.includes('未识别到')")
            page.wait_for_timeout(500)
            assert page.locator(".pause-marker").count() == 0
            checks.append("stale_async_session_result_discarded")
            page.locator('[data-session-id="fixture_a"]').click()
            page.wait_for_function("document.querySelectorAll('.pause-marker').length===1")
            page.locator("#trajectory-topic").select_option("slow_pose")
            page.wait_for_timeout(70)
            page.locator("#trajectory-topic").select_option("planned_path")
            page.wait_for_timeout(500)
            assert page.locator(".pause-marker").count() == 0
            assert "路径不能判断停顿" in page.locator("#pause-summary").inner_text()
            checks.append("stale_async_source_result_discarded")
            page.locator('[data-session-id="fixture_pending"]').click()
            assert page.locator(".pause-marker").count() == 0
            checks.append("unavailable_session_clears_markers")
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
    print(json.dumps({"status": "passed", "checks": checks, "page_errors": errors}))


if __name__ == "__main__":
    main()
