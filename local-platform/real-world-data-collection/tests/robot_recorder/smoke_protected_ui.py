"""Isolated browser fixture for the protected recorder. Never calls a real service."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright


STATIC = Path(__file__).resolve().parents[1] / "static"
DISK = {
    "available_bytes": 148_000_000_000,
    "total_bytes": 500_000_000_000,
    "used_bytes": 352_000_000_000,
    "reserve_bytes": 20_000_000_000,
    "stop_free_bytes": 22_000_000_000,
    "resume_free_bytes": 25_000_000_000,
    "blocked": False,
    "backlog_bytes": 8_400_000_000,
}


def status(**values):
    state = {
        "phase": "verified", "instruction": "???????????", "steps": ["????"],
        "disk": dict(DISK), "recording": {"bytes": 0, "duration_s": 0, "rate_bytes_s": 0, "active": False},
        "topics": [
            {"topic": "/camera1/usb_cam1/image_raw/image_compressed", "kind": "data", "type": "sensor_msgs/msg/CompressedImage", "status": "ok", "detail": "已收到消息（best_effort）"},
            {"topic": "/left_gripper/joint_states", "kind": "data", "type": "sensor_msgs/msg/JointState", "status": "ok", "detail": "已收到消息（best_effort）"},
            {"topic": "/chassis/cmd_vel", "kind": "command", "type": "geometry_msgs/msg/Twist", "status": "timeout", "detail": "可选指令，未操作时超时正常"},
        ],
        "return_status": {"state": "idle"}, "return_worker": {"enabled": True, "running": True},
    }
    state.update(values)
    return state


def history():
    return {"sessions": [
        {"run_id": "rec_20260922_153000_a124b123", "started_at": "2026-09-22T07:30:00Z", "instruction": "将桌上的物品放入收纳盒", "recording_status": "completed", "task_result": "success", "local_bytes": 8_400_000_000, "return_status": {"state": "uploading", "uploaded_bytes": 4_200_000_000, "total_bytes": 8_400_000_000, "current_file": "raw/bag/bag_0.mcap", "updated_at": "2026-09-22T07:35:10Z"}},
        {"run_id": "rec_20260922_114527_79abaee5", "started_at": "2026-09-22T03:45:27Z", "instruction": "从门口导航到桌边，完成物品抓取", "recording_status": "completed", "task_result": "partial", "result_reason": "导航已完成，抓取位置需要调整", "local_bytes": 82474, "cleaned": True, "return_status": {"state": "cleaned", "deleted_bytes": 16_965_849_043, "retained_bytes": 82474, "cpfs_destination": "/opt/vln-data/example/rec_20260922_114527_79abaee5"}},
    ], "disk": dict(DISK)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshot-dir", type=Path)
    args = parser.parse_args()
    errors = []
    posts = []
    current = status()
    checks = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1160}, device_scale_factor=1)
        page.on("pageerror", lambda error: errors.append(str(error)))

        def route_request(route):
            nonlocal current
            path = urlparse(route.request.url).path
            if urlparse(route.request.url).hostname != "recorder.test":
                raise AssertionError(f"Unexpected external request: {route.request.url}")
            if path in ("/", "/index.html", "/recorder.css", "/recorder.js"):
                name = "index.html" if path == "/" else path[1:]
                kind = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8"}[Path(name).suffix]
                route.fulfill(body=(STATIC / name).read_bytes(), content_type=kind)
            elif path == "/api/status":
                route.fulfill(json=current)
            elif path == "/api/history":
                route.fulfill(json=history())
            elif route.request.method == "POST":
                payload = route.request.post_data_json or {}
                posts.append({"path": path, "body": payload})
                if path == "/api/record/start":
                    current = status(phase="recording", run_id="new_run", instruction=payload["instruction"], recording={"bytes": 6_200_000_000, "duration_s": 132, "rate_bytes_s": 29_000_000, "active": True})
                elif path == "/api/record/stop":
                    current = status(phase="done", run_id="new_run", instruction=current["instruction"], task_result=payload["task_result"], result_reason=payload["result_reason"])
                route.fulfill(json=current)
            else:
                route.fulfill(status=404, json={"error": "fixture unknown endpoint"})

        page.route("**/*", route_request)
        page.goto("http://recorder.test/", wait_until="networkidle")
        page.evaluate("poll(false)")
        assert page.locator(".actions button").count() == 3
        assert page.locator("#btnStep,#btnAbort,#btnStepNow,#stepList").count() == 0
        assert "完成本步" not in page.locator("body").inner_text()
        assert page.locator("#instruction").input_value() == ""
        assert page.locator("#instructionWarning").is_visible()
        assert "请描述" in page.locator("#instruction").get_attribute("placeholder")
        assert not posts
        checks.extend(["exact_three_actions", "damaged_default_not_fabricated", "no_automatic_robot_actions"])

        page.locator("#instruction").fill("从门口走到桌边，把物品放入收纳盒。")
        page.locator("#bagName").fill("中文任务")
        page.evaluate("s=>render(s)", status())
        assert "收纳盒" in page.locator("#instruction").input_value(), "poll erased unsaved task"
        page.locator("#btnStart").click()
        page.wait_for_function("latestState.phase === 'recording' && !postBusy")
        assert posts[-1]["body"]["instruction"] == "从门口走到桌边，把物品放入收纳盒。"
        assert posts[-1]["body"]["steps"] == []
        assert "6.20 GB" == page.locator("#recordBytes").inner_text()
        assert page.locator("#recordDuration").inner_text() == "02:12"
        assert "29.0 MB/s" in page.locator("#recordRate").inner_text()
        assert page.locator("#instruction").get_attribute("readonly") is not None
        assert page.locator("#btnStop").is_enabled(), "no mandatory step gate should remain"
        checks.extend(["utf8_task_roundtrip", "unsaved_task_survives_poll", "live_bytes_time_rate", "no_step_gate"])

        count = len(posts)
        page.locator("#btnStop").click()
        assert len(posts) == count
        assert "选择本次任务结果" in page.locator("#error").inner_text()
        page.locator("#taskResult").select_option("partial")
        page.locator("#btnStop").click()
        assert len(posts) == count
        assert "结果说明" in page.locator("#error").inner_text()
        page.locator("#resultReason").fill("导航完成，抓取未完成")
        page.locator("#btnStop").click()
        page.wait_for_function("!postBusy && latestState.phase === 'done'")
        assert posts[-1]["body"] == {"task_result": "partial", "result_reason": "导航完成，抓取未完成"}
        checks.append("required_outcome_and_non_success_reason")

        blocked = status(disk={**DISK, "available_bytes": 19_000_000_000, "blocked": True, "blocked_reason": "磁盘仅余 19 GB，等待安全回传与清理"})
        page.evaluate("s=>render(s)", blocked)
        assert page.locator("#btnStart").is_disabled()
        assert "19 GB" in page.locator("#diskAlert").inner_text()
        page.evaluate("s=>render(s)", status(disk={}))
        assert page.locator("#btnStart").is_disabled(), "unknown disk must fail closed"
        page.evaluate("s=>render(s)", status(phase="awaiting_result", run_id="auto_stopped", pending_result=True))
        assert page.locator("#awaitingResult").is_visible()
        assert page.locator("#btnStop").is_enabled()
        assert page.locator("#btnVerify").is_disabled()
        assert page.locator("#taskResult").input_value() == ""
        checks.extend(["disk_block_and_unknown_fail_closed", "auto_stop_result_recovery", "outcome_reset_new_run"])

        page.evaluate("d=>renderHistory(d)", history())
        assert page.locator("#historyRows [role=progressbar]").count() == 1
        assert page.locator("#historyRows [role=progressbar]").get_attribute("aria-valuenow") == "50.0"
        assert "本地大文件已清理" in page.locator("#historyRows").inner_text()
        statuses = ["pending", "hashing", "uploading", "awaiting_cpfs", "cpfs_verified", "cleaning", "cleaned", "retry_wait", "error"]
        for state in statuses:
            data = {"sessions": [{"run_id": state, "local_bytes": 100, "instruction": "测试", "return_status": {"state": state}}]}
            page.evaluate("d=>renderHistory(d)", data)
            assert page.locator("#historyRows .state-label").inner_text()
            assert page.locator("#historyRows [role=progressbar]").count() == 0
        page.evaluate("d=>renderHistory(d)", {"sessions": [{"run_id": "filecount", "return_status": {"state": "uploading", "uploaded_files": 9, "total_files": 10}}]})
        assert "90" not in page.locator("#historyRows").inner_text()
        assert "不按文件数量估算百分比" in page.locator("#historyRows").inner_text()
        page.evaluate("d=>renderHistory(d)", {"sessions": [{"run_id": "mio", "return_status": {"state": "awaiting_cpfs", "uploaded_bytes": 100, "total_bytes": 100}}]})
        assert page.locator("#historyRows [role=progressbar]").count() == 0
        assert "源文件继续保留" in page.locator("#historyRows").inner_text()
        checks.extend(["byte_progress_not_file_count", "all_transfer_states", "minio_is_not_cpfs_verified"])

        attack = '<img src=x onerror="window.pwned=true">'
        page.evaluate("d=>renderHistory(d)", {"sessions": [{"run_id": attack, "instruction": attack, "result_reason": attack, "return_status": {"state": "error", "error": attack, "cpfs_destination": attack}}]})
        assert page.locator("#historyRows img").count() == 0
        assert attack in page.locator("#historyRows").inner_text()
        assert not page.evaluate("Boolean(window.pwned)")
        page.evaluate("connectionState(false)")
        assert page.locator("#btnStop").is_disabled()
        assert "显示上次状态" in page.locator("#connection").inner_text()
        checks.extend(["all_dynamic_text_xss_safe", "disconnect_disables_actions"])

        page.evaluate("connectionState(true)")
        page.evaluate("s=>render(s)", status(phase="recording", run_id="preview", instruction="从门口走到桌边，将桌上的物品放入收纳盒。", recording={"bytes": 6_200_000_000, "duration_s": 132, "rate_bytes_s": 29_000_000, "active": True}, return_status={"state": "recording"}))
        page.evaluate("d=>renderHistory(d)", history())
        if args.screenshot_dir:
            args.screenshot_dir.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(args.screenshot_dir / "recorder_desktop.png"), full_page=True)
        for width in (1440, 768, 390):
            page.set_viewport_size({"width": width, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), f"overflow at {width}"
        if args.screenshot_dir:
            page.screenshot(path=str(args.screenshot_dir / "recorder_mobile.png"), full_page=True)
        checks.append("responsive_1440_768_390")
        assert not errors, errors
        browser.close()
    print(json.dumps({"status": "passed", "checks": checks, "count": len(checks), "page_errors": errors, "mock_posts": len(posts), "real_service_requests": 0}, ensure_ascii=False))


if __name__ == "__main__":
    main()
