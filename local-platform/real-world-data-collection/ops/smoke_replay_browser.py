"""Read-only browser smoke test against a running replay service (Playwright)."""
import argparse
import json
from pathlib import Path

from playwright.sync_api import sync_playwright


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8093/")
    parser.add_argument("--channel", default="msedge")
    parser.add_argument("--output", type=Path, default=Path(__file__).parent)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=args.channel, headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1120}, device_scale_factor=1)
        errors, responses = [], []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("response", lambda response: responses.append(response.status) if "_web.mp4" in response.url else None)
        page.goto(args.url, wait_until="networkidle")
        page.wait_for_function('document.querySelector("video")?.readyState >= 1')
        video = page.locator("video")
        info = video.evaluate("v=>({duration:v.duration,width:v.videoWidth,height:v.videoHeight,rate:v.playbackRate,src:v.currentSrc,error:v.error?.message})")
        assert info["duration"] > 0 and info["width"] > 0 and info["rate"] == 1 and not info.get("error")
        video.evaluate("v=>{v.muted=true;return v.play()}")
        page.wait_for_function('document.querySelector("video").currentTime > 1')
        page.get_by_label("播放速度").select_option("2")
        assert video.evaluate("v=>v.playbackRate") == 2
        page.get_by_label("播放速度").select_option("1")
        video.evaluate("v=>{v.pause();v.currentTime=Math.min(12,v.duration*0.6)}")
        page.wait_for_function('!document.querySelector("video").seeking && document.querySelector("video").currentTime > 2')
        page.screenshot(path=str(args.output / "replay_browser_verified.png"), full_page=True)
        page.locator("#q").fill("not_a_real_session")
        assert "没有匹配记录" in page.locator("#runs").inner_text()
        page.locator("#q").fill("screen_smoke")
        assert page.locator("#runs .run").count() == 1
        page.locator("#q").fill("")
        page.get_by_role("button", name="刷新", exact=True).click()
        page.wait_for_function('document.querySelector("#detail video")?.readyState >= 1')
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), "mobile horizontal overflow"
        page.screenshot(path=str(args.output / "replay_mobile_verified.png"), full_page=True)
        page.route("**/api/runs", lambda route: route.fulfill(status=503, body='{}'))
        page.get_by_role("button", name="刷新", exact=True).click()
        page.wait_for_function('!document.querySelector("#list-error").hidden')
        page.unroute("**/api/runs")
        page.get_by_role("button", name="刷新", exact=True).click()
        page.wait_for_function('document.querySelector("#connection").dataset.state === "ready"')
        assert not errors, errors
        assert 206 in responses, responses
        print(json.dumps({"status": "passed", "video": info, "media_response_statuses": responses,
                          "checks": ["play", "seek", "rate", "filter", "refresh", "mobile_layout", "api_error_recovery"],
                          "page_errors": errors}, indent=2))
        browser.close()


if __name__ == "__main__":
    main()
