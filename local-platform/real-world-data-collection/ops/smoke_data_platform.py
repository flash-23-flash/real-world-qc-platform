"""Small live browser smoke check for the read-only MCAP data platform."""
import argparse
import json
import time
from playwright.sync_api import sync_playwright


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8093/data.html")
    parser.add_argument("--session", required=True)
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page(viewport={"width": 1680, "height": 1180})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(args.url + "?session=" + args.session, wait_until="domcontentloaded")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and page.locator("#topic-count").inner_text() == "0":
            page.wait_for_timeout(100)
        if page.locator("#topic-count").inner_text() == "0":
            raise AssertionError("topic list did not load")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and "已定位" not in page.locator("#snapshot-state").inner_text():
            page.wait_for_timeout(100)
        if "已定位" not in page.locator("#snapshot-state").inner_text():
            raise AssertionError("first MCAP snapshot did not load")
        result = {
            "title": page.title(),
            "topic_count": page.locator("#topic-count").inner_text(),
            "snapshot_state": page.locator("#snapshot-state").inner_text(),
            "camera_images": page.locator("#cameras img").count(),
            "annotation_panel": page.locator("#annotation-panel").count(),
            "qc_scripts": page.locator("script[src*=qc_workbench]").count(),
            "page_errors": errors,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        assert result["camera_images"] > 0
        assert result["annotation_panel"] == 0
        assert result["qc_scripts"] == 0
        assert not errors
        browser.close()


if __name__ == "__main__":
    main()
