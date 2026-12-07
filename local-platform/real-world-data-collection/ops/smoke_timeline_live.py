"""Read-only browser test against a real running timeline server; no ROS controls."""
import argparse
import json
import time
from pathlib import Path

from playwright.sync_api import sync_playwright


def wait_js(page, expression, timeout=60):
    """Poll via CDP evaluate; do not require CSP unsafe-eval for waitForFunction."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if page.evaluate(expression):
            return
        page.wait_for_timeout(100)
    raise AssertionError(f"Timed out waiting for {expression}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8092/timeline.html")
    parser.add_argument("--session", default="rec_20260922_110742_1575c94d")
    parser.add_argument("--output", type=Path, default=Path(__file__).parent)
    parser.add_argument("--expected-topics", type=int)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    evidence_name = "second" if args.session == "rec_20260922_110742_1575c94d" else "first" if args.session == "realworld_run_20260922_105214_8aa9e716" else "session"
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(viewport={"width": 1680, "height": 1180}, device_scale_factor=1)
        page.set_default_timeout(60000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(args.url + "?session=" + args.session, wait_until="domcontentloaded")
        wait_js(page,"document.querySelector('#snapshot-state').textContent.startsWith('已定位')")
        assert page.locator("#session-id").inner_text() == args.session
        assert page.locator("#trajectory-topic option:checked").inner_text() == "/tracked_pose"
        topic_count = int(page.locator("#topic-count").inner_text())
        assert topic_count > 0
        if args.expected_topics is not None:
            assert topic_count == args.expected_topics
        assert "?" not in page.locator("#session-title").inner_text()
        page.locator("#jump-time").fill("150")
        page.locator("#jump").click()
        wait_js(page,"document.querySelector('#snapshot-state').textContent.includes('02:30.000')")
        wait_js(page,"document.querySelector('#map-empty').hidden")
        assert page.locator("#cameras img:visible").count() == 4
        assert "map" in page.locator("#frame-label").inner_text()
        assert "gripper" in page.locator("#inspector-topic").inner_text()
        assert page.locator("#joint-values .joint-row").count() >= 1
        checks = ["real_topics_catalog", "robot_tracked_pose_default", "rgb_depth_4_cameras", "real_gripper_fields", "map_frame_trajectory", "friendly_title_fallback"]
        info = {"session": args.session, "health": page.locator("#health-text").inner_text(), "messages": page.locator("#metric-messages").inner_text(), "duration": page.locator("#metric-duration").inner_text(), "image_times": page.locator(".camera-stamp").all_inner_texts(), "ages": page.locator(".camera-age").all_inner_texts(), "pose": page.locator("#pose-label").inner_text()}
        page.screenshot(path=str(args.output / f"timeline_real_{evidence_name}_t150.png"), full_page=True)
        page.locator("#seek").evaluate("e=>{e.value=650;e.dispatchEvent(new Event('input'));e.dispatchEvent(new Event('change'))}")
        wait_js(page,"document.querySelector('#snapshot-state').textContent.includes('10:50.000')")
        page.locator("#topic-search").fill("right_arm/joint_states")
        page.locator("#topics .topic-name").click()
        wait_js(page,"document.querySelector('#snapshot-state').textContent.includes('10:50.000') && document.querySelector('#field-tree').textContent.includes('position')")
        page.locator("#topic-search").fill("")
        assert "right_arm" in page.locator("#inspector-topic").inner_text()
        page.locator("#step-forward").click()
        wait_js(page,"Number(document.querySelector('#seek').value)>650")
        wait_js(page,"document.querySelector('#snapshot-state').textContent.startsWith('已定位')")
        page.locator("#play").click()
        page.wait_for_timeout(900)
        page.locator("#play").click()
        wait_js(page,"document.querySelector('#snapshot-state').textContent.startsWith('已定位') && document.querySelector('#metric-time').textContent===document.querySelector('#current-time').textContent")
        assert float(page.locator("#seek").input_value()) > 650.5
        checks.extend(["real_seek_650s", "right_arm_selection", "actual_topic_message_step", "wallclock_play_and_final_pause_sync"])
        page.screenshot(path=str(args.output / f"timeline_real_{evidence_name}_manipulation.png"), full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path=str(args.output / f"timeline_real_{evidence_name}_mobile.png"), full_page=True)
        checks.append("real_390px_responsive")
        assert not errors, errors
        print(json.dumps({"status":"passed", "real_recording":True, "read_only":True, "checks":checks, "info":info, "page_errors":errors}, ensure_ascii=False, indent=2))
        browser.close()


if __name__ == "__main__":
    main()
