"""Mock-only compact QC layout, camera fetch and native-pixel regressions."""
import io
import json
import unittest
from urllib.parse import parse_qs, urlparse

from PIL import Image
from playwright.sync_api import expect
import test_qc_collaboration_browser as fixtures


class FocusedReviewBrowserTest(unittest.TestCase):
    setUpClass = classmethod(fixtures.SharedQCFrontendTest.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.SharedQCFrontendTest.tearDownClass.__func__)
    tearDown = fixtures.SharedQCFrontendTest.tearDown

    def setUp(self):
        self.snapshots = []
        self.image_requests = []
        self.native_size = (1920, 1440)
        names = [
            ("head", "/camera_head_front/color/image_raw/compressed", "image"),
            ("base", "/camera_chassis_front/color/image_raw/compressed", "image"),
            ("left", "/camera1/usb_cam1/image_raw/image_compressed", "image"),
            ("right", "/camera3/usb_cam3/image_raw/image_compressed", "image"),
            ("depth", "/camera_head_front/depth/image_raw", "depth"),
            ("chest", "/camera_chest_front/color/image_raw/compressed", "image"),
            ("base_depth", "/camera_chassis_front/depth/image_raw", "depth"),
            ("pose", "/tracked_pose", "pose"),
        ]
        self.topics = [{"id": id_, "topic": topic, "kind": kind,
                        "type": "sensor_msgs/msg/Image" if kind != "pose" else "geometry_msgs/msg/PoseStamped",
                        "count": 100, "first_t": 1, "last_t": 359} for id_, topic, kind in names]
        image = Image.new("RGB", (640, 480), (65, 110, 140))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        self.preview = buffer.getvalue()
        fixtures.SharedQCFrontendTest.setUp(self)
        self.page.set_viewport_size({"width": 1920, "height": 1080})
        self.page.wait_for_function("document.querySelector('#cameras img')?.naturalWidth > 0")
        expect(self.page.locator("body")).to_have_class("qc-only-platform qc-focused-review")

    def route(self, route):
        parsed = urlparse(route.request.url)
        path, query = parsed.path, parse_qs(parsed.query)
        if path == "/api/timeline/sessions":
            body = {"sessions": [{"id": "demo", "title": "RGB navigation fixture", "status": "ready", "duration_s": 360, "size_bytes": 2000}], "storage_mode": "cpfs"}
        elif path == "/api/timeline/demo":
            body = {"id": "demo", "duration_s": 360, "clock": "bag_log_time", "topics": self.topics}
        elif path == "/api/timeline/demo/snapshot":
            t = float(query["t"][0])
            ids = query["topics"][0].split(",")
            self.snapshots.append(ids)
            body = {"t": t, "samples": []}
            for id_ in ids:
                item = {"topic_id": id_, "sample_id": f"{id_}-{t}", "status": "ok", "t": t - .1,
                        "age_s": .1, "bag_timestamp_ns": "1780000000000000000", "header_timestamp_ns": "1779999999990000000", "frame_id": "camera_optical"}
                if id_ != "pose":
                    item.update(image_url=f"/fixture.png?camera={id_}&t={t}", payload={"width": self.native_size[0], "height": self.native_size[1], "preview_only": True})
                else:
                    item["payload"] = {}
                body["samples"].append(item)
        elif path == "/api/timeline/demo/trajectory":
            body = {"groups": [{"frame_id": "map", "points": [{"t": 0, "x": 0, "y": 0, "yaw": 0}, {"t": 5, "x": 1, "y": 0, "yaw": 0}]}]}
        elif path == "/fixture.png":
            self.image_requests.append(query["camera"][0])
            route.fulfill(body=self.preview, content_type="image/png")
            return
        else:
            fixtures.SharedQCFrontendTest.route(self, route)
            return
        route.fulfill(body=json.dumps(body), content_type="application/json")

    def test_only_four_default_rgb_streams_and_optional_depth(self):
        expect(self.page.locator("#cameras .camera-card")).to_have_count(4)
        self.assertEqual({"head", "base", "left", "right"}, set(self.image_requests))
        self.assertTrue(all(not set(ids) & {"depth", "chest", "base_depth"} for ids in self.snapshots))
        self.page.locator("#qc-select-cameras").click()
        expect(self.page.locator(".qc-topics-disclosure")).to_have_attribute("open", "")
        depth = self.page.get_by_role("checkbox", name="同步回放 /camera_head_front/depth/image_raw", exact=True)
        depth.check()
        expect(self.page.locator('#cameras .camera-card[data-topic-id="depth"]')).to_be_visible()
        self.page.wait_for_function("document.querySelector('[data-topic-id=depth] img')?.naturalWidth > 0")
        self.assertIn("depth", self.image_requests)
        depth.uncheck()
        expect(self.page.locator("#cameras .camera-card")).to_have_count(4)

    def test_independent_form_scroll_preserves_preview_and_hand_symmetry(self):
        for _ in range(6):
            self.page.locator("#qc-add-segment").evaluate("el=>el.click()")
        for width, height in [(1920, 1080), (1600, 900), (1366, 768)]:
            with self.subTest(width=width, height=height):
                self.page.set_viewport_size({"width": width, "height": height})
                self.page.locator("#qc-review-scroll").evaluate("el=>el.scrollTop=0")
                before = self.page.locator("#cameras").bounding_box()
                self.page.locator("#qc-review-scroll").evaluate("el=>el.scrollTop=el.scrollHeight")
                after = self.page.locator("#cameras").bounding_box()
                self.assertEqual(before, after)
                layout = self.page.evaluate("""() => {
                  const rect=el=>{const r=el.getBoundingClientRect();return {x:r.x,y:r.y,right:r.right,bottom:r.bottom,height:r.height};};
                  const form=document.querySelector('#qc-review-scroll');
                  return {form:rect(form),scrolled:form.scrollTop>0,overflow:getComputedStyle(form).overflowY,
                    left:rect(document.querySelector('[data-gripper-position=left]')),
                    right:rect(document.querySelector('[data-gripper-position=right]')),
                    grid:rect(document.querySelector('#cameras')),dock:rect(document.querySelector('.timeline-dock')),
                    docWidth:document.documentElement.scrollWidth, viewportWidth:innerWidth};
                }""")
                self.assertTrue(layout["scrolled"])
                self.assertEqual("auto", layout["overflow"])
                self.assertGreaterEqual(layout["form"]["height"], 200)
                self.assertLessEqual(layout["form"]["bottom"], height)
                self.assertLessEqual(layout["dock"]["bottom"], layout["form"]["y"])
                self.assertEqual(layout["left"]["y"], layout["right"]["y"])
                self.assertLess(layout["left"]["x"], layout["right"]["x"])
                self.assertLessEqual(layout["docWidth"], width)

    def test_small_screen_normal_scroll_and_draft_retained(self):
        self.page.locator("#qc-add-segment").click()
        self.page.locator('[data-key="instruction"]').fill("保留我的草稿")
        for width, height in [(1000, 700), (390, 844)]:
            self.page.set_viewport_size({"width": width, "height": height})
            self.assertEqual("visible", self.page.locator("#qc-review-scroll").evaluate("el=>getComputedStyle(el).overflowY"))
            self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)
        self.page.reload()
        expect(self.page.locator('[data-key="instruction"]')).to_have_value("保留我的草稿")
        self.assertFalse(self.mutations)

    def test_native_pixel_coordinate_black_bars_and_latest_sample_timestamp(self):
        self.page.evaluate("document.addEventListener('vln:pixel-pick',e=>{window.lastPixel=e.detail;window.pixelCount=(window.pixelCount||0)+1;})")
        img = self.page.locator('.camera-card[data-topic-id="head"] img')
        img.click(position={"x": 2, "y": 2})  # 4:3 preview within a 16:9 card: left black bar.
        self.assertIsNone(self.page.evaluate("window.lastPixel || null"))
        img.click()
        picked = self.page.evaluate("window.lastPixel")
        self.assertEqual((1920, 1440), (picked["width"], picked["height"]))
        self.assertAlmostEqual(960, picked["x"], delta=10)
        self.assertAlmostEqual(720, picked["y"], delta=10)
        self.assertAlmostEqual(.9, picked["t"], delta=.001)
        self.page.locator("#jump-time").fill("15")
        self.page.locator("#jump").click()
        expect(self.page.locator("#snapshot-state")).to_contain_text("00:15.000")
        img.click()
        latest = self.page.evaluate("window.lastPixel")
        self.assertAlmostEqual(14.9, latest["t"], delta=.001)
        self.assertEqual("head-15.0", latest["sample_id"])
        self.assertEqual("native_image_pixels", latest["coordinate_space"])

    def test_pixel_rejects_pending_frame_and_missing_native_dimensions(self):
        self.page.evaluate("document.addEventListener('vln:pixel-pick',e=>{window.lastPixel=e.detail;})")
        img = self.page.locator('.camera-card[data-topic-id="head"] img')
        img.evaluate("el=>el.closest('.camera-visual').classList.add('pending')")
        img.click()
        self.assertIsNone(self.page.evaluate("window.lastPixel || null"))
        img.evaluate("el=>{el.closest('.camera-visual').classList.remove('pending');el.__pixelSample.payload.width=null;}")
        img.click()
        self.assertIsNone(self.page.evaluate("window.lastPixel || null"))
        expect(self.page.locator("#toast")).to_contain_text("缺少原始图像尺寸或时间")

    def jump_to(self, seconds):
        self.page.locator("#jump-time").fill(str(seconds))
        self.page.locator("#jump").click()

    def test_image_429_and_503_retry_then_success(self):
        attempts = {}
        def busy_once(route):
            camera = parse_qs(urlparse(route.request.url).query)["camera"][0]
            attempts[camera] = attempts.get(camera, 0) + 1
            if attempts[camera] == 1:
                route.fulfill(status=429 if camera in {"head", "left"} else 503,
                              headers={"Retry-After": ".1"}, body="Preview busy")
            else:
                self.route(route)
        self.page.route("**/fixture.png*", busy_once)
        self.jump_to(20)
        expect(self.page.locator("#snapshot-state")).to_contain_text("正在等待服务器")
        expect(self.page.locator("#snapshot-state")).to_contain_text("已定位 00:20.000", timeout=10000)
        expect(self.page.locator("#cameras img:not([hidden])")).to_have_count(4)
        self.assertEqual({"head": 2, "left": 2, "base": 2, "right": 2}, attempts)

    def test_no_more_than_two_image_requests_in_flight(self):
        held, requests = [], []
        def hold(route):
            held.append(route)
            requests.append(route.request.url)
        self.page.route("**/fixture.png*", hold)
        self.jump_to(25)
        self.page.wait_for_timeout(150)
        self.assertEqual(2, len(requests))
        self.route(held.pop(0))
        self.page.wait_for_timeout(150)
        self.assertEqual(3, len(requests))
        self.assertEqual(2, len(held))
        self.route(held.pop(0))
        self.page.wait_for_timeout(150)
        self.assertEqual(4, len(requests))
        self.assertEqual(2, len(held))
        for route in held:
            self.route(route)
        expect(self.page.locator("#snapshot-state")).to_contain_text("已定位 00:25.000")

    def test_seek_cancels_backoff_and_old_queued_images(self):
        abandoned = []
        def hold_old_cursor(route):
            query = parse_qs(urlparse(route.request.url).query)
            if float(query["t"][0]) == 40:
                abandoned.append(route.request.url)
                route.fulfill(status=429, body="Preview busy")
            else:
                self.route(route)
        self.page.route("**/fixture.png*", hold_old_cursor)
        self.jump_to(40)
        expect(self.page.locator("#snapshot-state")).to_contain_text("正在等待服务器")
        self.jump_to(60)
        expect(self.page.locator("#snapshot-state")).to_contain_text("已定位 01:00.000")
        self.page.wait_for_timeout(1500)
        self.assertEqual(2, len(abandoned))  # Only the first two, no retries or queued images.
        self.assertEqual([59.9] * 4, self.page.locator("#cameras img").evaluate_all("els=>els.map(el=>el.__pixelSample.t)"))
        expect(self.page.locator("#snapshot-state")).to_contain_text("已定位 01:00.000")

    def test_snapshot_and_trajectory_get_retry_but_permanent_404_does_not(self):
        attempts = {"snapshot": 0, "trajectory": 0, "image": 0}
        def busy_json(route):
            key = urlparse(route.request.url).path.rsplit("/", 1)[-1]
            attempts[key] += 1
            if attempts[key] == 1:
                route.fulfill(status=429, body="Busy")
            else:
                self.route(route)
        self.page.route("**/demo/snapshot?*", busy_json)
        self.page.route("**/demo/trajectory?*", busy_json)
        self.page.locator("#trajectory-topic").dispatch_event("change")
        self.jump_to(30)
        expect(self.page.locator("#snapshot-state")).to_contain_text("已定位 00:30.000", timeout=10000)
        expect(self.page.locator("#trajectory-note")).to_contain_text("真实位姿序列")
        self.assertEqual((2, 2), (attempts["snapshot"], attempts["trajectory"]))
        def missing_image(route):
            attempts["image"] += 1
            route.fulfill(status=404, body="Missing image")
        self.page.route("**/fixture.png*", missing_image)
        self.jump_to(31)
        expect(self.page.locator("#snapshot-state")).to_contain_text("4 路画面暂不可用")
        self.assertEqual(4, attempts["image"])

    def test_busy_retries_are_bounded_and_do_not_publish_old_pixels(self):
        attempts = []
        def always_busy(route):
            attempts.append(route.request.url)
            route.fulfill(status=503, body="Busy")
        # Keep one selected camera for a tight bound (4 attempts including initial).
        for camera in ("left", "right", "base"):
            topic = next(t["topic"] for t in self.topics if t["id"] == camera)
            self.page.get_by_role("checkbox", name=f"同步回放 {topic}", exact=True, include_hidden=True).evaluate("el=>{el.checked=false;el.dispatchEvent(new Event('change',{bubbles:true}));}")
        expect(self.page.locator("#cameras .camera-card")).to_have_count(1)
        self.page.route("**/fixture.png*", always_busy)
        self.jump_to(50)
        expect(self.page.locator("#snapshot-state")).to_contain_text("1 路画面暂不可用", timeout=10000)
        self.assertEqual(4, len(attempts))
        self.assertIsNone(self.page.locator("#cameras img").evaluate("el=>el.__pixelSample"))
        expect(self.page.locator(".camera-overlay")).to_contain_text("本轮重试已用完")


if __name__ == "__main__":
    unittest.main()
